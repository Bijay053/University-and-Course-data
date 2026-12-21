"""IELTS / PTE / TOEFL / Cambridge / Duolingo extractor.

Ported from Node ``extractEnglishRequirements`` family in
``artifacts/api-server/src/routes/scrape.ts`` (lines 2426-3175).
We keep the same multi-pattern cascade: each test runs three patterns
("with no band below X", "X overall with Y in each band", explicit
subscores) before falling through to a broad "<TEST> <number>" match.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from bs4 import BeautifulSoup

from app.services.scraper.extractors._text import compact, html_to_text
from app.services.scraper.extractors.base import ExtractionResult

log = logging.getLogger(__name__)


field_keys = (
    "ielts_overall",
    "pte_overall",
    "toefl_overall",
    "cambridge_overall",
    "duolingo_overall",
)


# ---------------------------------------------------------------------------
# Per-band floor helpers
# ---------------------------------------------------------------------------
# Many AU universities use the phrase "no individual band below X" (or
# equivalent) directly after stating the overall score, e.g.:
#   "Academic IELTS minimum overall band of 6.5 with no individual band below 6.0"
#   "PTE Academic 58 with no communicative skill below 50"
#   "TOEFL iBT 79 with no section below 17"
#
# The rich patterns (Pattern 1 / PTE Pattern 1) already capture this for
# the most common phrasing, but they can fail when a word like "minimum"
# appears between the test name and "overall".  The fallback broad patterns
# (Pattern 5, PTE Pattern 3, etc.) then catch the overall but return
# None for all four band scores, silently under-populating the DB.
#
# _PER_BAND_FLOOR_RE and _try_floor() are applied inside each extractor's
# "overall-only" fallback return paths so the floor value is always
# captured when it appears within 250 chars of the overall match.
#
# NOTE: per-band values written via _try_floor() land in the ExtractionResult
# normalized dict (→ payload) but NOT in a separate evidence row, so the
# sibling cache cannot propagate them to other courses.  This is intentional
# until source-type gating for sibling propagation ships (Week 1 pending).

_PER_BAND_FLOOR_RE = re.compile(
    r"no\s+(?:individual\s+|sub[\s-]?score\s+|skill\s+)?"
    r"(?:band|score|skill|section|component|element|sub[\s-]?test)\s+"
    r"(?:less\s+than|below|lower\s+than|under)\s+"
    r"(\d+(?:\.\d)?)",
    re.IGNORECASE,
)

# Second floor idiom: "a minimum score of 5.5 in each of the four components"
# (UniSQ and similar AU phrasings).  The number PRECEDES the "in each" clause,
# unlike the "no band below" idiom where it follows.
_PER_BAND_FLOOR_RE_EACH = re.compile(
    r"(?:minimum|min\.?|at\s+least|no\s+less\s+than)\s+"
    r"(?:score\s+of\s+|of\s+)?"
    r"([0-9]+(?:\.[0-9]+)?)\s+"
    r"in\s+(?:"
    r"(?:each|every|all|any)(?:\s+(?:(?:of\s+the\s+)?(?:four|4)\s+)?(?:individual\s+)?"
    r"(?:components?|elements?|bands?|sections?|skills?|sub[\s-]?(?:scores?|tests?)|areas?|parts?)"
    r"(?:\s+(?:area|areas|category|categories|skill|skills))?)?"
    r"|(?:(?:of\s+the\s+)?(?:four|4)\s+)?(?:individual\s+)?"
    r"(?:components?|elements?|bands?|sections?|skills?|sub[\s-]?(?:scores?|tests?)|areas?|parts?)"
    r"(?:\s+(?:area|areas|category|categories|skill|skills))?"
    r")\b",
    re.IGNORECASE,
)

_PER_BAND_FLOOR_POSTFIX = re.compile(
    r"\b([0-9]+(?:\.[0-9]+)?)\s+minimum\s+in\s+each\s+"
    r"(?:sub[\s-]*)?(?:skill|component|band|section)s?\b",
    re.IGNORECASE,
)

# A named component is not a uniform floor.  Keep unpublished components empty:
# "IELTS 6.0 (including 5.5 in academic writing)" sets writing only.
_IELTS_NAMED_COMPONENT_RE = re.compile(
    r"(?:including|with|and)\s+"
    r"([4-9](?:\.[0-9])?)\s+in\s+(?:academic\s+)?"
    r"(listening|reading|writing|speaking)\b",
    re.IGNORECASE,
)


def _try_floor(text: str, match_end: int, lo: float, hi: float) -> float | None:
    """Search for a per-band floor clause within 250 chars after *match_end*.

    Returns the floor value when it falls within [lo, hi], else None.
    Searches both forward (floor follows the overall) and a small window
    before (floor precedes the overall in some table layouts).
    """
    window = text[max(0, match_end - 50):match_end + 250]
    m = _PER_BAND_FLOOR_RE.search(window)
    if m:
        v = float(m.group(1))
        if lo <= v <= hi:
            return v
    # Also handle "minimum score of X in each [of the four] components/bands" —
    # the number precedes the "in each" clause rather than following "no band below".
    m2 = _PER_BAND_FLOOR_RE_EACH.search(window)
    if m2:
        v = float(m2.group(1))
        if lo <= v <= hi:
            return v
    postfix = _PER_BAND_FLOOR_POSTFIX.search(window)
    if postfix:
        value = float(postfix.group(1))
        if lo <= value <= hi:
            return value
    return None


def _try_named_ielts_components(
    text: str, match_end: int, overall: float
) -> dict[str, float]:
    """Return only explicitly named IELTS component minima near an overall."""
    window = text[max(0, match_end - 50):match_end + 250]
    found: dict[str, float] = {}
    for match in _IELTS_NAMED_COMPONENT_RE.finditer(window):
        value = float(match.group(1))
        if 4.0 <= value <= overall:
            found[match.group(2).lower()] = value
    return found


_ENGLISH_SUBTEST_REQUIREMENT_RE = re.compile(
        r"\bEnglish language requirements\s*:?\s*"
        r"(?:IELTS\s*(?:\(Academic\)\s*)?)?"
        r"([4-9](?:\.[05])?)\s+overall\s+with\s+"
        r"no\s+(?:individual\s+)?sub[\s-]?test\s+"
        r"(?:less\s+than|below|lower\s+than|under)\s+"
        r"([4-9](?:\.[05])?)(?!\d|\.\d)",
        re.I,
)


# Exit / graduation / professional-registration language requirements describe
# the score needed AFTER completing the degree (e.g. "When you graduate, you
# will then need to show that you have language skills at IELTS level 7.0 with
# no element below 6.5" or NMC/HCPC/SWE registration). They must never override
# the course's entry/admission IELTS requirement.
_EXIT_ENGLISH_SENTENCE_RE = re.compile(
    r"(?i)\b(?:"
    r"when\s+you\s+graduate"
    r"|(?:upon|on|after|at|by|before)\s+(?:your\s+)?graduation"
    r"|to\s+graduate\b"
    r"|exit\s+(?:english|language|ielts)\s+requirement"
    r"|(?:for|to\s+apply\s+for|to\s+achieve|for\s+entry\s+onto)\s+"
    r"(?:professional\s+|nmc|hcpc|gmc|swe|gphc|gdc|sra|ahpra|nursing|midwifery|social\s+work)\s*registration"
    r"|register\s+with\s+(?:the\s+)?(?:nmc|hcpc|gmc|swe|gphc|gdc|ahpra|social\s+work\s+england)"
    r"|on\s+completion\s+of\s+(?:the|your)\s+(?:course|degree|programme|program)"
    r")\b"
)


def _strip_exit_english_requirements(text: str) -> str:
    """Remove sentences describing exit/graduation/professional-registration
    English language levels so entry/admission requirements are extracted."""
    if not text or not _EXIT_ENGLISH_SENTENCE_RE.search(text):
        return text
    sentences = re.split(r"(?<=[.!?])\s+|\n+", text)
    kept = [s for s in sentences if not _EXIT_ENGLISH_SENTENCE_RE.search(s)]
    return " ".join(kept)


_ALT_PATHWAY_ENGLISH_SENTENCE_RE = re.compile(
    r"(?i)\b(?:"
    r"(?:to\s+study|for)\s+(?:the\s+)?(?:enhanced\s+)?extended\s+masters?"
    r"|enhanced\s+extended\s+masters?\s+(?:programme|program|course|route|pathway)"
    r"|pre[- ]?sessional\s+english"
    r")\b"
)


def _strip_alternative_pathway_english(text: str) -> str:
    """Remove sentences describing alternative-pathway (e.g. Enhanced Extended
    Masters / pre-sessional English) IELTS requirements when the page also
    publishes the standard course's own IELTS requirement."""
    if not text or not _ALT_PATHWAY_ENGLISH_SENTENCE_RE.search(text):
        return text
    sentences = re.split(r"(?<=[.!?])\s+|\n+", text)
    kept = [s for s in sentences if not _ALT_PATHWAY_ENGLISH_SENTENCE_RE.search(s)]
    cleaned = " ".join(kept)
    if cleaned and re.search(r"\bielts\b", cleaned, re.I):
        return cleaned
    return text


# --- IELTS (overall + subscores 4.0-9.0) -------------------------------------
def _ielts(text: str) -> dict[str, float] | None:
    text = _strip_exit_english_requirements(text)
    text = _strip_alternative_pathway_english(text)
    four_skills = re.search(
        r"\bIELTS\s*(?:\(\s*Academic\s*\)\s*)?(?:Academic\s+)?"
        r"Overall\s+([4-9](?:\.[05])?)\s+with\s+([4-9](?:\.[05])?)\s+"
        r"in\s+each\s+of\s+the\s+four\s+language\s+skills\b",
        text, re.I,
    )
    if four_skills:
        overall, floor = map(float, four_skills.groups())
        tail = text[four_skills.end():four_skills.end() + 180]
        tail = re.split(r"\b(?:TOEFL|Pearson|PTE|Postgraduate courses|Undergraduate courses)\b",
                        tail, maxsplit=1, flags=re.I)[0]
        conditional = re.search(
            r"\b(?:except|however|but)\b|\b(?:writing|speaking|reading|listening)\b"
            r".{0,25}\b[4-9](?:\.[05])?\b", tail, re.I,
        )
        if 4 <= floor <= overall <= 9 and not conditional:
            return dict(overall=overall, listening=floor, reading=floor,
                        writing=floor, speaking=floor)
    # Some course pages label IELTS prose only as English language
    # requirements. Require an adjacent explicit overall + uniform floor;
    # never borrow an unlabelled number or a score from another test.
    heading = _ENGLISH_SUBTEST_REQUIREMENT_RE.search(text)
    if heading:
        overall, floor = map(float, heading.groups())
        if 4 <= floor <= overall <= 9:
            return dict(overall=overall, listening=floor, reading=floor,
                        writing=floor, speaking=floor)
    # Score-before-IELTS phrasing with an explicit uniform component floor:
    # "minimum level of 6.5 IELTS (and minimum of 5.5 in each element)" or
    # "6.5 IELTS (with no less than 5.5 in any component)".
    m = re.search(
        r"\b(?:minimum(?:\s+level)?\s+of\s+)?([4-9](?:\.[05])?)\s+"
        r"(?:academic\s+)?ielts(?:\s+academic)?\s*\(\s*"
        r"(?:and\s+|with\s+)?(?:(?:a\s+)?minimum(?:\s+of)?|no(?:t)?\s+(?:less|lower)\s+than|at\s+least)\s+"
        r"([4-9](?:\.[05])?)\s+in\s+(?:each|every|any|all(?:\s+four)?)\s+"
        r"(?:individual\s+)?(?:element|component|band|skill|section)s?\s*\)",
        text,
        re.I,
    )
    if m:
        ov, mn = float(m.group(1)), float(m.group(2))
        if 4 <= mn <= ov <= 9:
            return {
                "overall": ov,
                "listening": mn,
                "reading": mn,
                "writing": mn,
                "speaking": mn,
            }

    # "Overall Academic IELTS band score of 6.0, with no band less than 6.0"
    # — common in embedded course JSON where "overall" precedes the test name.
    m = re.search(
        r"\boverall\s+(?:academic\s+)?ielts\s+(?:band\s+)?score\s+of\s+"
        r"([0-9]+(?:\.[0-9]+)?)"
        r"[^0-9\n]{0,80}?(?:no\s+(?:individual\s+)?band\s+(?:score\s+)?"
        r"(?:below|less\s+than|lower\s+than|under))\s*"
        r"([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I,
    )
    if m:
        ov, mn = float(m.group(1)), float(m.group(2))
        if 4 <= mn <= ov <= 9:
            return {
                "overall": ov,
                "listening": mn,
                "reading": mn,
                "writing": mn,
                "speaking": mn,
            }

    # Pattern 1: "IELTS overall 6.0 with no band below 5.5"
    # — also matches "Academic IELTS Overall 6.0, with no band below 5.5"
    #   (PDF policy phrasing; allow leading "Academic " prefix and a
    #    short punctuation bridge between the overall score and the
    #    "no band below" clause).
    # — also matches "IELTS Academic: Overall score 6.5, with no band below 6.0"
    #   (VIT prose phrasing; the optional `(?:score\s+|band\s+|of\s+)?`
    #    bridge between "overall" and the digit was missing in PR-1 and
    #    caused 100% of VIT staged rows to land with IELTS=— even though
    #    the prose plainly says it. Same fix below for PTE/TOEFL).
    m = re.search(
        r"(?:academic\s+)?ielts(?:\s+academic)?[^a-z0-9]{0,20}overall\s*"
        r"(?:score\s+|band\s+|score\s+of\s+|of\s+)?"
        r"([0-9]+(?:\.[0-9]+)?)"
        r"[^a-z0-9]{0,15}(?:with\s*)?(?:no\s+(?:individual\s+)?(?:band|component|element|score)\s+(?:part\s+|score\s+)?(?:below|less\s+than|lower\s+than)|"
        r"minimum\s+of|no\s+score\s+(?:less\s+than|lower\s+than))\s*([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I,
    )
    if m:
        ov, mn = float(m.group(1)), float(m.group(2))
        if 4 <= ov <= 9 and 4 <= mn <= 9:
            return {"overall": ov, "listening": mn, "reading": mn, "writing": mn, "speaking": mn}

    # Pattern 1b: "Academic IELTS 6.5 (no band less than 6.0)" / "IELTS 6.5 with
    # no band below 6.0" — the overall score follows IELTS *directly* (no
    # "overall" keyword), then a short bridge leads to "no band less than /
    # below / not less than / minimum of".  This is Torrens's standard phrase
    # for postgraduate requirements.  Placed after Pattern 1 so the richer
    # "IELTS overall X no band below Y" form (with the explicit "overall"
    # keyword) wins first; Pattern 1b catches only the bare-score variant.
    m = re.search(
        r"(?:academic\s+)?ielts(?:\s+academic)?[:\s]+"
        r"([0-9]+(?:\.[0-9]+)?)"
        r"[^0-9\n]{0,50}?(?:no\s+(?:individual\s+)?(?:band|component|score|element)\s+(?:part\s+|score\s+)?(?:below|less\s+than|under|lower\s+than)|"
        r"no(?:t)?\s+(?:less|lower)\s+than|minimum\s+(?:band\s+)?(?:of\s+)?)"
        r"\s*([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I,
    )
    if m:
        ov, mn = float(m.group(1)), float(m.group(2))
        if 4 <= ov <= 9 and 4 <= mn <= 9:
            return {"overall": ov, "listening": mn, "reading": mn, "writing": mn, "speaking": mn}

    # Pattern 1b2: "IELTS score of a minimum of 6.5 with no band less than 6.0"
    # — Ozford / Alpine.js-style phrasing where the overall score is preceded by
    #   "score of a minimum of" (not a bare digit or an "overall" keyword).
    #   Pattern 1b fails here because the score doesn't follow IELTS directly;
    #   Pattern 1c fails because there's no "overall" keyword at all.
    #   Bridge: [^\n0-9]{0,40}? crosses "score of a minimum of " safely.
    m = re.search(
        r"(?:academic\s+)?ielts(?:\s+academic)?[:\s]+[^\n0-9]{0,40}?"
        r"([0-9]+(?:\.[0-9]+)?)"
        r"[^0-9\n]{0,60}?(?:no\s+(?:individual\s+)?(?:band|component|score|element)\s+"
        r"(?:part\s+|score\s+)?(?:below|less\s+than|lower\s+than|under)|"
        r"no(?:t)?\s+(?:less|lower)\s+than|minimum\s+(?:band\s+)?(?:of\s+)?)"
        r"\s*([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I,
    )
    if m:
        ov, mn = float(m.group(1)), float(m.group(2))
        if 4 <= ov <= 9 and 4 <= mn <= 9 and mn <= ov:
            return {"overall": ov, "listening": mn, "reading": mn, "writing": mn, "speaking": mn}

    # Pattern 1c: "IELTS minimum overall band of 6.5 with no individual band below 6.0"
    # — extends Pattern 1 to handle 1-3 intervening words (e.g. "minimum",
    #   "academic minimum") between the test name and the "overall" keyword.
    #   Pattern 1 uses [^a-z0-9]{0,20} (non-alpha bridge) which stops at the
    #   first letter of "minimum", causing the ACAP/AU common phrasing to fall
    #   through to the broad Pattern 5 fallback which drops all band scores.
    m = re.search(
        r"(?:academic\s+)?ielts(?:\s+academic)?\s+"
        r"(?:\w+\s+){0,3}"
        r"overall\s*(?:band\s+)?(?:score\s+)?(?:of\s+)?"
        r"([0-9]+(?:\.[0-9]+)?)"
        r"[^a-z0-9]{0,20}(?:with\s*)?(?:no\s+(?:individual\s+)?band\s+(?:score\s+)?(?:below|less\s+than|lower\s+than)|"
        r"minimum\s+of|no\s+score\s+(?:less\s+than|lower\s+than))\s*([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I,
    )
    if m:
        ov, mn = float(m.group(1)), float(m.group(2))
        if 4 <= ov <= 9 and 4 <= mn <= 9:
            return {"overall": ov, "listening": mn, "reading": mn, "writing": mn, "speaking": mn}

    # Pattern 1d (split-component): "IELTS 7.0 in three components (listening,
    # reading, and speaking) and minimum score of 6.5 in writing"
    # — NMBA / AHPRA standard phrasing for Nursing, Midwifery and allied-health
    #   programs across all AU universities.  Three bands take the higher value;
    #   one exception band (almost always writing) takes a lower value.
    #
    # Also handles the inverse form:
    #   "IELTS 6.5 in writing and 7.0 in all other components"
    #
    # Rule: overall is set to the *higher* of the two values.  Per-band scores
    # land in the normalized dict (not separate evidence rows) so the sibling
    # cache cannot propagate them — intentional until source-type gating ships.

    # Forward: higher score first, applied to 2-3 named bands, lower score to 1 band
    _band_name = r"(?:listening|reading|writing|speaking)"
    _band_list = (
        r"("
        + _band_name
        + r"(?:(?:\s*,\s*|\s+)(?:and\s+|or\s+)?"
        + _band_name
        + r"){1,3})"
    )
    m = re.search(
        r"(?:academic\s+)?ielts(?:\s+academic)?[^a-z0-9]{0,20}"
        r"([0-9]+(?:\.[0-9]+)?)\s+in\s+"      # group 1: higher score
        r"(?:(?:three|3|all|two|2)\s+)?(?:components?\s*)?"
        r"\(?" + _band_list + r"\)?\s*"        # group 2: named bands
        r"(?:,?\s*and\s+|;\s*|,\s*|\s+with\s+|\s+)"
        r"(?:(?:minimum|min)\s+(?:score\s+)?of\s+|at\s+least\s+)?"
        r"([0-9]+(?:\.[0-9]+)?)\s+in\s+"      # group 3: lower score
        r"(listening|reading|writing|speaking)",  # group 4: exception band
        text,
        re.I,
    )
    if m:
        higher, lower, exc = float(m.group(1)), float(m.group(3)), m.group(4).lower()
        if 4 <= higher <= 9 and 4 <= lower <= 9 and lower <= higher:
            result: dict[str, float | None] = {
                "overall": higher,
                "listening": higher, "reading": higher,
                "writing": higher, "speaking": higher,
            }
            result[exc] = lower
            return result

    # Inverse: exception band first, remaining bands second ("all other components")
    # Bridge uses [^0-9]{0,30}? (not [^a-z0-9]) so it can cross the word "and"
    # between the exception band name and the higher score.
    m = re.search(
        r"(?:academic\s+)?ielts(?:\s+academic)?[^a-z0-9]{0,20}"
        r"([0-9]+(?:\.[0-9]+)?)\s+in\s+"      # group 1: lower score
        r"(listening|reading|writing|speaking)"  # group 2: exception band
        r"[^0-9]{0,30}?"                        # bridge: allow "and", "with" etc.
        r"(?:(?:minimum|min)\s+(?:score\s+)?of\s+|at\s+least\s+)?"
        r"([0-9]+(?:\.[0-9]+)?)\s+in\s+"      # group 3: higher score
        r"(?:all\s+)?(?:other\s+)?(?:components?|bands?|skills?|areas?)",
        text,
        re.I,
    )
    if m:
        lower, exc, higher = float(m.group(1)), m.group(2).lower(), float(m.group(3))
        if 4 <= higher <= 9 and 4 <= lower <= 9 and lower <= higher:
            result = {
                "overall": higher,
                "listening": higher, "reading": higher,
                "writing": higher, "speaking": higher,
            }
            result[exc] = lower
            return result

    # Pattern 2a: AUT wording — "IELTS (Academic) 6.5 overall with all
    # bands 6.0 or higher". The collective band label precedes the floor,
    # unlike Pattern 2 below where the score precedes "in each band".
    m = re.search(
        r"ielts(?:\s*\(\s*academic\s*\)|\s+academic)?"
        r"[^a-z0-9]{0,20}([0-9]+(?:\.[0-9]+)?)\s*overall"
        r"[^a-z0-9]{0,30}(?:with\s*)?(?:all|each)\s+"
        r"(?:bands?|components?|sections?|skills?)\s+"
        r"([0-9]+(?:\.[0-9]+)?)(?:\s+or\s+(?:higher|above|more))?",
        text,
        re.I,
    )
    if m:
        ov, ea = float(m.group(1)), float(m.group(2))
        if 4 <= ov <= 9 and 4 <= ea <= ov:
            return {
                "overall": ov,
                "listening": ea,
                "reading": ea,
                "writing": ea,
                "speaking": ea,
            }

    # Pattern 2: "IELTS 6.5 overall with 6.0 in each band"
    m = re.search(
        r"ielts(?:\s+academic)?[^a-z0-9]{0,20}([0-9]+(?:\.[0-9]+)?)\s*overall"
        r"[^a-z0-9]{0,20}(?:with\s*)?([0-9]+(?:\.[0-9]+)?)\s*"
        r"(?:in\s+each\s+(?:band|component|section)|each\s+(?:band|component|section))",
        text,
        re.I,
    )
    if m:
        ov, ea = float(m.group(1)), float(m.group(2))
        if 4 <= ov <= 9 and 4 <= ea <= 9:
            return {"overall": ov, "listening": ea, "reading": ea, "writing": ea, "speaking": ea}

    # Pattern 3: explicit subscores in order (L → R → W → S)
    m = re.search(
        r"ielts(?:\s+academic)?.*?overall\s*([0-9]+(?:\.[0-9]+)?).*?"
        r"listening\s*([0-9]+(?:\.[0-9]+)?).*?reading\s*([0-9]+(?:\.[0-9]+)?).*?"
        r"writing\s*([0-9]+(?:\.[0-9]+)?).*?speaking\s*([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I | re.S,
    )
    if m:
        return {
            "overall": float(m.group(1)),
            "listening": float(m.group(2)),
            "reading": float(m.group(3)),
            "writing": float(m.group(4)),
            "speaking": float(m.group(5)),
        }

    # Pattern 3.5: order-independent subscores with optional "minimum" prefix.
    # Handles SCU-style table layout where the order is Overall → Listening →
    # Speaking → Reading → Writing (speaking before reading) and each band score
    # is written as "minimum 6.0" rather than a bare digit.
    # e.g. "Category Score Overall 6.5 Listening minimum 6.0 Speaking minimum 6.0
    #        Reading minimum 6.0 Writing minimum 6.0"
    # Requires at least 2 of the 4 band rows to be present before returning, to
    # avoid a false positive when the page only lists overall.
    _BS = r"[\s:.\-]+(?:(?:minimum|min\.?|at\s+least)\s+)?"
    _ov35 = re.search(
        r"ielts(?:\s+academic)?.{0,600}?overall" + _BS + r"([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I | re.S,
    )
    if _ov35:
        _l35 = re.search(r"\blistening" + _BS + r"([0-9]+(?:\.[0-9]+)?)\b", text, re.I)
        _r35 = re.search(r"\breading" + _BS + r"([0-9]+(?:\.[0-9]+)?)\b", text, re.I)
        _w35 = re.search(r"\bwriting" + _BS + r"([0-9]+(?:\.[0-9]+)?)\b", text, re.I)
        _s35 = re.search(r"\bspeaking" + _BS + r"([0-9]+(?:\.[0-9]+)?)\b", text, re.I)
        if sum(1 for _b in [_l35, _r35, _w35, _s35] if _b) >= 2:
            _ov35_val = float(_ov35.group(1))
            if 4 <= _ov35_val <= 9:
                def _b35(_bm: re.Match | None) -> float | None:
                    if not _bm:
                        return None
                    _v = float(_bm.group(1))
                    return _v if 4 <= _v <= 9 else None
                return {
                    "overall": _ov35_val,
                    "listening": _b35(_l35),
                    "reading": _b35(_r35),
                    "writing": _b35(_w35),
                    "speaking": _b35(_s35),
                }

    # Pattern 4: overall near "ielts" + standalone subscores.
    # The optional `(?:\s+(?:band\s+)?score)?` bridge after "overall"
    # lets us also catch Gemini Vision's verbose phrasing — e.g.
    # "IELTS Academic Overall Band Score: 6.5" — which is what ASA's
    # MaSTER.png OCR returns. The sub-score regexes use `[\s:.\-]+` (not
    # `\s*`) so "IELTS Academic listening: 6" parses; the leading `\b`
    # plus a 12-char window (with no other digit and no other test name)
    # keeps us from picking up unrelated numbers from elsewhere on the page.
    # The _BAND_SEP bridge also allows an optional qualifier word
    # ("minimum", "min.", "at least") between the band label and the digit
    # so "Listening minimum 6.0" style tables are captured (SCU/AU layout).
    _BAND_SEP = r"[\s:.\-]+(?:(?:minimum|min\.?|at\s+least)\s+)?"
    overall_m = re.search(
        r"ielts(?:\s+academic)?.{0,120}?overall(?:\s+band)?(?:\s+score)?"
        r"[\s:.\-]+([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I | re.S,
    )
    listen_m = re.search(r"\blistening" + _BAND_SEP + r"([0-9]+(?:\.[0-9]+)?)\b", text, re.I)
    read_m = re.search(r"\breading" + _BAND_SEP + r"([0-9]+(?:\.[0-9]+)?)\b", text, re.I)
    write_m = re.search(r"\bwriting" + _BAND_SEP + r"([0-9]+(?:\.[0-9]+)?)\b", text, re.I)
    speak_m = re.search(r"\bspeaking" + _BAND_SEP + r"([0-9]+(?:\.[0-9]+)?)\b", text, re.I)
    if overall_m and (listen_m or read_m or write_m or speak_m):
        ov = float(overall_m.group(1))
        if 4 <= ov <= 9:
            def _sub(m: re.Match | None) -> float | None:
                if not m:
                    return None
                v = float(m.group(1))
                # IELTS sub-bands live in the same 4-9 range as overall;
                # anything outside is a false positive from neighbouring
                # text (e.g. "writing 60" caught from a PTE skill row).
                return v if 4 <= v <= 9 else None
            return {
                "overall": ov,
                "listening": _sub(listen_m),
                "reading": _sub(read_m),
                "writing": _sub(write_m),
                "speaking": _sub(speak_m),
            }

    # Pattern 4.5 (vision-friendly bare overall): "IELTS overall: 6.5"
    # — the format Gemini Vision returns per the per_course_vision prompt
    # template. Pattern 5 below uses `[^a-z0-9]{0,50}?` between "ielts"
    # and the digit, but the word "overall" between them blocks the
    # match (it's letters). Without this pattern, prod ASA scrape showed
    # IELTS=— for every staged course even when vision OCR printed
    # `IELTS overall: 6.0`. Placed AFTER patterns 1-4 so a richer match
    # (with "no band below" / per-skill subscores) wins, but BEFORE
    # Pattern 5 so this exact-shape match wins over ambiguous broad hits.
    # Optional "(band )?score" bridge mirrors Pattern 4 — handles Gemini's
    # "IELTS Academic Overall Band Score: 6.5" output that previously left
    # IELTS=— even when overall was clearly stated.
    m = re.search(
        r"\bielts(?:\s+academic)?\s+overall(?:\s+band)?(?:\s+score)?"
        r"[\s:.\-]{0,8}([4-9](?:\.[0-9])?)\b",
        text,
        re.I,
    )
    if m:
        ov = float(m.group(1))
        if 4 <= ov <= 9:
            floor = _try_floor(text, m.end(), 4.0, 9.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            return {"overall": ov, "listening": None, "reading": None, "writing": None, "speaking": None}

    # Pattern 4.6 (split overall/band — UWL phrasing): the overall score sits in
    # a banner ("6.0 IELTS or above" or "IELTS 6.0 or above") while the per-band
    # floor lives in the body prose ("a minimum of IELTS 5.5 for each of the four
    # individual components (Reading, Writing, Speaking and Listening)").
    # University of West London is the canonical case.  Without this, Pattern 5's
    # broad fallback grabs the 5.5 (per-band floor) as the overall and drops the
    # true 6.0 overall.  Both signals must be present, so this cannot false-positive
    # on a page that only states a single bare score.
    m_ov = re.search(
        r"(?:ielts\s+([4-9](?:\.[0-9])?)|([4-9](?:\.[0-9])?)\s+ielts)"
        r"\s+or\s+(?:above|higher|more)",
        text,
        re.I,
    )
    m_band = re.search(
        r"(?:minimum|min\.?|at\s+least)\s+(?:of\s+)?ielts\s+([4-9](?:\.[0-9])?)\s+"
        r"(?:for|in|of)\s+each\s+(?:of\s+the\s+(?:four|4)\s+)?"
        r"(?:individual\s+)?(?:components?|bands?|sections?|skills?)",
        text,
        re.I,
    )
    if m_ov and m_band:
        ov = float(m_ov.group(1) or m_ov.group(2))
        bd = float(m_band.group(1))
        if 4 <= ov <= 9 and 4 <= bd <= 9 and bd <= ov:
            return {"overall": ov, "listening": bd, "reading": bd, "writing": bd, "speaking": bd}

    # Pattern 5: broad "minimum IELTS 6.0", "IELTS 6.0 or higher", "IELTS: 6.5",
    # "IELTS (Academic): 6.5" — bridge uses [^\n0-9] (not [^a-z0-9]) so it
    # can cross lowercase words like "(Academic)" without stopping early.
    broad = re.search(
        r"(?:minimum\s+)?ielts[^\n0-9]{0,80}?([4-9](?:\.[05])?)",
        text,
        re.I,
    ) or re.search(
        r"ielts[^a-z0-9]{0,80}?([4-9](?:\.[05])?)\s*"
        r"(?:or\s+(?:above|higher|more)|minimum|overall|and\s+above|plus)",
        text,
        re.I,
    )
    if broad:
        ov = float(broad.group(1))
        if 4 <= ov <= 9:
            floor = _try_floor(text, broad.end(), 4.0, 9.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            named = _try_named_ielts_components(text, broad.end(), ov)
            return {
                "overall": ov,
                "listening": named.get("listening"),
                "reading": named.get("reading"),
                "writing": named.get("writing"),
                "speaking": named.get("speaking"),
            }

    # Pattern 6: score BEFORE the IELTS keyword — "a score of 6.5 on the IELTS
    # test", "6.5 in IELTS Academic", "at least 7.0 on IELTS", "band score of
    # 6.5 on the IELTS Academic examination".
    #
    # All 5 earlier patterns start with the "ielts" keyword and look forward to
    # a number. This reverse-order gap means pages that phrase requirements as
    # "achieve 6.5 on the IELTS" or "a band score of 6.5 in IELTS Academic"
    # silently return None for every course even when the score is clearly stated.
    #
    # We require "in" or "on" between the digit and "ielts" to keep the match
    # tight — bare "6.5 ielts" (no preposition) is too ambiguous. The word
    # boundary `\b` after "ielts" prevents matching "ielts academic" when the
    # label continues with subscores on the same line.
    # The negative lookbehind `(?<![0-9.])` prevents matching the trailing
    # digit of a larger number: in "3.5 on the IELTS", `\b` alone would still
    # match "5" (because "." is a non-word char), giving the spurious score 5.0.
    # The lookbehind requires that the digit not be preceded by another digit
    # or decimal point, so "5" in "3.5" is correctly excluded.
    m = re.search(
        r"(?<![0-9.])([4-9](?:\.[05])?)\s+(?:in|on)\s+(?:the\s+)?(?:academic\s+)?ielts\b",
        text,
        re.I,
    )
    if m:
        ov = float(m.group(1))
        if 4 <= ov <= 9:
            floor = _try_floor(text, m.end(), 4.0, 9.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            return {"overall": ov, "listening": None, "reading": None, "writing": None, "speaking": None}

    return None


# --- PTE (10-90) -------------------------------------------------------------
def _pte(text: str) -> dict[str, float] | None:
    # Pattern 1 (rich): "PTE Academic 50 with no skill below 36"
    # — also matches "PTE Academic: Overall score 58, with no communicative
    #   skill below 50" (VIT-style prose where "score" sits between
    #   "overall" and the digit; same regression class as IELTS pattern 1).
    m = re.search(
        r"\bpte\b(?:\s+academic)?[^a-z0-9]{0,20}"
        r"(?:overall\s*(?:score\s+|band\s+|score\s+of\s+|of\s+)?)?"
        r"([0-9]+(?:\.[0-9]+)?)\s*"
        r"(?:with\s*)?(?:no\s+(?:communicative\s+)?skill\s+below|minimum\s+of|"
        r"no\s+score\s+less\s+than)\s*([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I,
    )
    if m:
        ov, mn = float(m.group(1)), float(m.group(2))
        if 10 <= ov <= 90 and 10 <= mn <= 90:
            return {"overall": ov, "listening": mn, "reading": mn, "writing": mn, "speaking": mn}
    # Pattern 2 (table): "PTE Academic | 50 | 36"  /  "PTE  50  36"
    # PDF tables flatten to whitespace-separated runs after pypdf
    # extraction. Two adjacent numbers in the PTE band → overall + min.
    # Bug G: Without this, ASA's requirements PDF emits IELTS but
    # nothing else because the table layout breaks the rich pattern.
    #
    # Negative-lookahead `(?:(?!\bpte\b).)` between the two numbers
    # prevents the false match the architect flagged: prose like
    # "PTE 70 then PTE 80" used to be parsed as overall=70 / min=80,
    # fabricating a subscore from a comparison sentence. Requiring no
    # second `pte` mention between the captured numbers narrows the
    # match to a single row.
    m = re.search(
        r"\bpte\b(?:\s+academic)?(?:(?!\bpte\b)[^\n0-9]){1,60}?([1-9][0-9])\b"
        r"(?:(?!\bpte\b)[^\n0-9]){1,40}?([1-9][0-9])\b",
        text,
        re.I,
    )
    if m:
        ov, mn = float(m.group(1)), float(m.group(2))
        # The minimum-skill score must not exceed the overall — that's
        # the second sanity gate against accidentally pairing two
        # unrelated numbers from neighbouring rows.
        if 10 <= ov <= 90 and 10 <= mn <= ov:
            return {"overall": ov, "listening": mn, "reading": mn, "writing": mn, "speaking": mn}
    # Pattern 2.5 (vision-friendly bare overall): "PTE overall: 50" /
    # "PTE Academic overall 58" — Gemini Vision's own response format
    # per the per_course_vision prompt template. Pattern 3 below uses
    # `[^a-z0-9]{0,40}?` between "pte" and the digit, but the word
    # "overall" between them blocks the match (it's letters). Without
    # this pattern, prod ASA scrape showed PTE=— for every staged
    # course even when vision OCR printed `PTE overall: 50`. Placed
    # before Pattern 3 so the explicit "overall" shape wins.
    # Optional "(band )?score" bridge handles Gemini's verbose phrasing
    # — e.g. "PTE Academic Overall score: 58" from ASA's MaSTER.png
    # OCR — that previously left PTE=— even when the value was clearly
    # stated. Mirrors the same fix to IELTS Pattern 4.5.
    m = re.search(
        r"\bpte(?:\s+academic)?\s+overall(?:\s+band)?(?:\s+score)?"
        r"[\s:.\-]{0,8}([1-9][0-9])\b",
        text,
        re.I,
    )
    if m:
        ov = float(m.group(1))
        if 10 <= ov <= 90:
            floor = _try_floor(text, m.end(), 10.0, 90.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            return {"overall": ov, "listening": None, "reading": None, "writing": None, "speaking": None}

    # Pattern 3 (broad): "PTE 50" / "PTE: 50" / "PTE Academic: 58" /
    # "PTE (Academic): 58" — bridge uses [^\n0-9] so it can cross lowercase
    # words like "(Academic): " that [^a-z0-9] would stop at.
    m = re.search(
        r"\bpte\b[^\n0-9]{0,60}?([1-9][0-9])\b", text, re.I
    )
    if m:
        ov = float(m.group(1))
        if 10 <= ov <= 90:
            floor = _try_floor(text, m.end(), 10.0, 90.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            return {"overall": ov, "listening": None, "reading": None, "writing": None, "speaking": None}

    # Pattern 3b (full name): "Pearson Test of English Academic 58" /
    # "Pearson Test of English: 50" — some institutions write out the full
    # test name rather than the "PTE" abbreviation.  Placed after Pattern 3
    # to keep it as a catch-all for the long-form variant.
    m = re.search(
        r"pearson\s+test\s+of\s+english(?:\s+academic)?[^\n0-9]{0,60}?([1-9][0-9])\b",
        text,
        re.I,
    )
    if m:
        ov = float(m.group(1))
        if 10 <= ov <= 90:
            floor = _try_floor(text, m.end(), 10.0, 90.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            return {"overall": ov, "listening": None, "reading": None, "writing": None, "speaking": None}

    # Pattern 4 (reverse-order): "50 in PTE Academic" / "a score of 50 in the
    # PTE" / "50 on Pearson Test of English Academic".
    #
    # All three earlier patterns anchor on the PTE keyword and look forward to
    # a number.  This reverse-order gap means phrases like "achieve 50 in PTE
    # Academic" or "50 on the Pearson Test of English" silently return None.
    #
    # We require "in" or "on" between the digit and the test name to keep the
    # match tight — bare "50 PTE" (no preposition) is ambiguous in table
    # contexts.  The negative lookbehind (?<![0-9.]) prevents matching the
    # trailing digit of a larger number (e.g. "150" → "50").
    m = re.search(
        r"(?<![0-9.])([1-9][0-9])\s+(?:in|on)\s+(?:the\s+)?"
        r"(?:pearson\s+test\s+of\s+english|pte)(?:\s+academic)?\b",
        text,
        re.I,
    )
    if m:
        ov = float(m.group(1))
        if 10 <= ov <= 90:
            floor = _try_floor(text, m.end(), 10.0, 90.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            return {"overall": ov, "listening": None, "reading": None, "writing": None, "speaking": None}

    return None


# --- TOEFL (0-120) -----------------------------------------------------------
def _toefl(text: str) -> dict[str, float] | None:
    # Explicit single-skill requirement: "TOEFL Internet-based Test (iBT)
    # minimum overall score of 79 with a minimum writing score of 21".
    # The generic floor parser must not copy the writing-only minimum into
    # listening, reading, and speaking.
    m = re.search(
        r"toefl(?:\s+(?:internet[-\s]*based\s+test\s*(?:\(ibt\))?|ibt))?"
        r"[^\n]{0,120}?\boverall\s+score\s+(?:of\s+)?"
        r"([0-9]{2,3})\b[^\n]{0,100}?"
        r"\bminimum\s+writing\s+score\s+(?:of\s+)?([0-9]{1,2})\b",
        text,
        re.I,
    )
    if m:
        overall, writing = float(m.group(1)), float(m.group(2))
        if 30 <= overall <= 120 and 0 <= writing <= 30:
            return {
                "overall": overall,
                "listening": None,
                "reading": None,
                "writing": writing,
                "speaking": None,
            }

    # Pattern 1 (rich): "TOEFL iBT 60 with no section below 12"
    # — also matches "TOEFL iBT: Overall score 87, with no section below 17"
    #   (VIT-style prose; same regression class as IELTS pattern 1).
    m = re.search(
        r"toefl(?:\s+ibt)?[^a-z0-9]{0,20}"
        r"(?:overall\s*(?:score\s+|band\s+|score\s+of\s+|of\s+)?)?"
        r"([0-9]+(?:\.[0-9]+)?)\s*"
        r"(?:with\s*)?(?:no\s+(?:band|section|subscore)\s+below|minimum\s+of|"
        r"no\s+score\s+less\s+than)\s*([0-9]+(?:\.[0-9]+)?)",
        text,
        re.I,
    )
    if m:
        ov, mn = float(m.group(1)), float(m.group(2))
        if 30 <= ov <= 120 and 0 <= mn <= 30:
            return {"overall": ov, "listening": mn, "reading": mn, "writing": mn, "speaking": mn}
    # Table layout: "TOEFL iBT  60  12" or "TOEFL | 60 | 12".
    m = re.search(
        r"toefl(?:\s+ibt)?[^\n0-9]{1,60}?([0-9]{2,3})\b[^\n0-9]{1,40}?([0-9]{1,2})\b",
        text,
        re.I,
    )
    if m:
        ov, mn = float(m.group(1)), float(m.group(2))
        if 30 <= ov <= 120 and 0 <= mn <= 30:
            return {"overall": ov, "listening": mn, "reading": mn, "writing": mn, "speaking": mn}
    m = re.search(r"toefl(?:\s+ibt)?[:\s]+([0-9]{2,3})", text, re.I)
    if m:
        ov = float(m.group(1))
        if 30 <= ov <= 120:
            floor = _try_floor(text, m.end(), 0.0, 30.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            return {"overall": ov, "listening": None, "reading": None, "writing": None, "speaking": None}
    # Pattern 2.5 (vision-friendly overall): "TOEFL overall: 87" /
    # "TOEFL iBT overall 87" / "TOEFL iBT Overall score: 87" — Gemini
    # Vision's own response format.  Placed before the broad lookahead
    # fallback so the explicit "overall" keyword shape wins and produces a
    # result even if the broad fallback would also fire.  Mirrors PTE
    # Pattern 2.5 and IELTS Pattern 4.5.
    m = re.search(
        r"\btoefl(?:\s+ibt)?\s+overall(?:\s+score)?[\s:.\-]{0,8}([0-9]{2,3})\b",
        text,
        re.I,
    )
    if m:
        ov = float(m.group(1))
        if 30 <= ov <= 120:
            floor = _try_floor(text, m.end(), 0.0, 30.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            return {"overall": ov, "listening": None, "reading": None, "writing": None, "speaking": None}
    # Loosest fallback: "TOEFL ... 60" within a short window — covers
    # PDFs that render "TOEFL iBT     60" with multiple spaces.
    m = re.search(r"toefl(?:\s+ibt)?[^\n0-9]{1,60}?([0-9]{2,3})\b", text, re.I)
    if m:
        ov = float(m.group(1))
        if 30 <= ov <= 120:
            floor = _try_floor(text, m.end(), 0.0, 30.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            return {"overall": ov, "listening": None, "reading": None, "writing": None, "speaking": None}

    # Pattern 4 (reverse-order): "87 in TOEFL iBT" / "87 on the TOEFL" /
    # "a score of 87 on the TOEFL iBT".
    #
    # All earlier patterns anchor on the TOEFL keyword and look forward to a
    # number.  This gap means "achieve 87 in TOEFL iBT" silently returns None.
    # We require "in" or "on" to keep the match tight.  The negative lookbehind
    # (?<![0-9.]) prevents matching the trailing digits of larger numbers.
    # Floor of 30 avoids matching TOEFL section scores (0-30) as overall.
    m = re.search(
        r"(?<![0-9.])([0-9]{2,3})\s+(?:in|on)\s+(?:the\s+)?toefl(?:\s+ibt)?\b",
        text,
        re.I,
    )
    if m:
        ov = float(m.group(1))
        if 30 <= ov <= 120:
            floor = _try_floor(text, m.end(), 0.0, 30.0)
            if floor is not None:
                return {"overall": ov, "listening": floor, "reading": floor, "writing": floor, "speaking": floor}
            return {"overall": ov, "listening": None, "reading": None, "writing": None, "speaking": None}

    return None


# --- Cambridge CAE / C1 Advanced / C2 Proficiency (140-230) -----------------
# Aliases recognised:
#   • "cambridge" / "cambridge english" (broad)
#   • "CAE" (Certificate in Advanced English — C1 level)
#   • "C1 Advanced" (renamed label post-2015)
#   • "CPE" (Certificate of Proficiency in English — C2 level)
#   • "C2 Proficiency" (renamed label post-2015)
# All variants use the same 140-230 numeric scale.
_CAM_ALT = r"(?:cambridge(?:\s+english)?|cae|cpe|c1\s*advanced|c2\s*proficiency)"


def _cambridge(text: str) -> float | None:
    for pat in (
        # Forward-order: keyword then 3-digit score within 40 chars.
        _CAM_ALT + r"[^0-9]{0,40}?(\d{3})\b",
        # Reverse-order: 3-digit score then keyword within 20 chars.
        r"\b(\d{3})[^0-9]{0,20}" + _CAM_ALT,
        # Table layout — wider window between label and number to clear
        # the cells in between. Capped at 80 chars so we don't cross row
        # boundaries.
        _CAM_ALT + r"[^\n0-9]{1,80}?(\d{3})\b",
    ):
        m = re.search(pat, text, re.I)
        if m:
            v = int(m.group(1))
            if 140 <= v <= 230:
                return float(v)
    return None


# --- Duolingo (50-160) -------------------------------------------------------
def _duolingo(text: str) -> float | None:
    for pat in (
        r"duolingo(?:\s+english\s+test)?[:\s]*(?:overall\s*(?:score\s*)?(?:of\s*)?)?(\d{2,3})",
        r"\bDET\b[:\s]+(\d{2,3})",
        # Table layout: "Duolingo English Test  105"
        r"duolingo(?:\s+english\s+test)?[^\n0-9]{1,80}?(\d{2,3})",
        # Bare DET in a table row.
        r"\bDET\b[^\n0-9]{1,40}?(\d{2,3})",
        # Reverse-order: "105 in the Duolingo English Test" / "105 on Duolingo"
        # / "105 in DET". All forward patterns anchor on the test name and look
        # forward to a score; this catches the inverted phrasing used by some
        # institutions. We require "in" or "on" + a boundary to keep the match
        # tight. Negative lookbehind prevents matching trailing digits of larger
        # numbers (e.g. "1105" → "105").
        r"(?<![0-9])(\d{2,3})\s+(?:in|on)\s+(?:the\s+)?(?:duolingo(?:\s+english\s+test)?|det)\b",
    ):
        m = re.search(pat, text, re.I)
        if m:
            v = int(m.group(1))
            if 50 <= v <= 160:
                return float(v)
    return None


def _ielts_evidence_quote(text: str, scores: dict[str, float] | None) -> str:
    """Keep a contiguous score-bearing quotation, never the page's navigation."""
    if not scores:
        return ""
    anchors = re.finditer(r"\bIELTS\b|English language requirements", text, re.I)
    for index, match in enumerate(anchors):
        if index >= 32:
            break
        quote = text[max(0, match.start() - 80):match.start() + 1100]
        if _ielts(quote) == scores:
            return quote
    # Cross-section or otherwise unlocatable values are not citation proof.
    return ""


def _emit(test: str, scores: dict[str, float] | float | None, snippet: str) -> list[ExtractionResult]:
    if scores is None:
        return []
    if test == "ielts":
        # Other tests share labels such as "overall" and "reading". Never
        # serialize their 100–200 point scales as IELTS, even after a regex hit.
        def valid_band(value: Any) -> bool:
            return isinstance(value, (int, float)) and 0 <= value <= 9 and value * 2 == int(value * 2)

        if isinstance(scores, dict):
            if not valid_band(scores.get("overall")):
                return []
            scores = {key: value for key, value in scores.items() if valid_band(value)}
        elif not valid_band(scores):
            return []
    out: list[ExtractionResult] = []
    if isinstance(scores, dict):
        normalized: dict[str, Any] = {}
        for k, v in scores.items():
            if v is None:
                continue
            if k == "overall":
                normalized[f"{test}_overall"] = v
            else:
                normalized[f"{test}_{k}"] = v
        out.append(
            ExtractionResult(
                field_key=f"{test}_overall",
                value=scores.get("overall"),
                normalized=normalized,
                confidence=0.85,
                snippet=snippet[:1200 if test == "ielts" else 200],
                method="regex",
            )
        )
    else:
        out.append(
            ExtractionResult(
                field_key=f"{test}_overall",
                value=scores,
                normalized={f"{test}_overall": scores},
                confidence=0.7,
                snippet=snippet[:200],
                method="regex",
            )
        )
    return out


# --- Equivalence-table fallback (PR-1.5 hot-fix #3) --------------------------
# Many AU/UK universities (VIT, Macquarie, etc.) only state IELTS in plain
# prose and bury PTE/TOEFL/CAE inside a multi-row equivalence <table>:
#
#   | IELTS | PTE  | TOEFL | CAE |
#   | 6.5   | 55   | 81    | 176 |
#
# The regex extractors below cannot read this layout — they search prose, not
# table cells, so the table values look like noise to them. Vision OCR on the
# table image is unreliable (in prod we saw 20 vision hits but only 11 PTE
# rows landed because vision often grabs the wrong cell). Parsing the HTML
# directly is both cheaper and accurate.
#
# Strategy: after the prose extractors run, if we have an IELTS overall but
# are missing PTE/TOEFL/CAE, look up the matching IELTS row in the page's
# equivalence table and fill from there. Only fills missing slots — never
# overwrites a higher-confidence prose extraction.

# Order matters — TOEFL/PTE/Cambridge headers commonly reference "as per
# IELTS website" as flavour text, so IELTS must be the last thing we check.
def _classify_test_label(label_lc: str) -> str | None:
    if "toefl" in label_lc:
        return "toefl"
    if "pte" in label_lc or "pearson" in label_lc:
        return "pte"
    if "cambridge" in label_lc or re.search(r"\bcae\b", label_lc):
        return "cambridge"
    if "duolingo" in label_lc or re.search(r"\bdet\b", label_lc):
        return "duolingo"
    if "kite" in label_lc:
        # KITE (Kaplan International Tools for English) is not a slot we score.
        return None
    if "ielts" in label_lc:
        return "ielts"
    return None


def _is_equivalence_table(table) -> bool:
    """A test-equivalence table mentions IELTS plus at least one other test."""
    headers = " ".join(th.get_text(" ", strip=True) for th in table.find_all("th"))
    headers_lc = headers.lower()
    if "ielts" not in headers_lc:
        return False
    return any(t in headers_lc for t in ("pte", "pearson", "toefl", "cambridge", "cae", "duolingo"))


def _parse_equivalence_table(table) -> dict[float, dict[str, float]]:
    """Return ``{ielts_overall: {pte: x, toefl: y, cambridge: z, ...}, ...}``.

    Handles two-row headers (group + sub-column) and rowspan/colspan cells.
    Returns an empty dict on any parse failure — never raises.
    """
    try:
        thead = table.find("thead")
        header_rows = thead.find_all("tr") if thead else []
        if len(header_rows) < 2:
            # Single-header tables (rare for equivalence layouts) — skip.
            return {}

        # Expand row-1 colspans → per-column test-group name.
        group_per_col: list[str | None] = []
        for th in header_rows[0].find_all(["th", "td"]):
            label = th.get_text(" ", strip=True).lower()
            span = int(th.get("colspan", "1") or "1")
            group_per_col.extend([_classify_test_label(label)] * span)

        # Expand row-2 colspans → per-column sub-label ("overall", "Listening", ...).
        sub_per_col: list[str] = []
        for th in header_rows[1].find_all(["th", "td"]):
            label = th.get_text(" ", strip=True).lower()
            span = int(th.get("colspan", "1") or "1")
            sub_per_col.extend([label] * span)

        n = max(len(group_per_col), len(sub_per_col))
        group_per_col += [None] * (n - len(group_per_col))
        sub_per_col += [""] * (n - len(sub_per_col))

        # Map each test → column index of its 'overall'.
        overall_col: dict[str, int] = {}
        # Map (test, sub_label) → column index for non-overall sub-skills.
        subskill_col: dict[tuple[str, str], int] = {}
        for i, (g, s) in enumerate(zip(group_per_col, sub_per_col)):
            if not g:
                continue
            if s == "overall":
                if g not in overall_col:
                    overall_col[g] = i
            elif s in ("listening", "writing", "reading", "speaking"):
                subskill_col[(g, s)] = i
        # IELTS sometimes labels its first column with prose like "band score"
        # rather than the literal "overall" — fall back to the leftmost
        # IELTS-group column when that happens.
        if "ielts" not in overall_col:
            for i, g in enumerate(group_per_col):
                if g == "ielts":
                    overall_col["ielts"] = i
                    break
        if "ielts" not in overall_col:
            return {}

        tbody = table.find("tbody")
        if not tbody:
            return {}

        out: dict[float, dict[str, float]] = {}
        # rowspan carry-over: column index → (text, remaining_rows).
        carry: dict[int, list] = {}
        for tr in tbody.find_all("tr"):
            cells: dict[int, str] = {}
            # Apply current carry first.
            for col, entry in list(carry.items()):
                cells[col] = entry[0]
                entry[1] -= 1
                if entry[1] <= 0:
                    del carry[col]
            # Now walk this row's <td>s, skipping columns already filled.
            col = 0
            for td in tr.find_all("td"):
                while col in cells and col < n:
                    col += 1
                if col >= n:
                    break
                text = td.get_text(" ", strip=True)
                colspan = int(td.get("colspan", "1") or "1")
                rowspan = int(td.get("rowspan", "1") or "1")
                for k in range(colspan):
                    cells[col + k] = text
                    if rowspan > 1:
                        carry[col + k] = [text, rowspan - 1]
                col += colspan

            ielts_text = cells.get(overall_col["ielts"], "").strip()
            mm = re.match(r"^([0-9]+(?:\.[0-9]+)?)$", ielts_text)
            if not mm:
                continue
            ielts_val = float(mm.group(1))
            if not (4 <= ielts_val <= 9):
                continue

            row_data: dict[str, float] = {}
            for test, c in overall_col.items():
                if test == "ielts":
                    continue
                t = cells.get(c, "").strip()
                m2 = re.match(r"^([0-9]+(?:\.[0-9]+)?)$", t)
                if not m2:
                    continue
                v = float(m2.group(1))
                # Apply per-test sanity bounds.
                if test == "pte" and not (10 <= v <= 90):
                    continue
                if test == "toefl" and not (0 <= v <= 120):
                    continue
                if test == "cambridge" and not (140 <= v <= 230):
                    continue
                if test == "duolingo" and not (50 <= v <= 160):
                    continue
                row_data[test] = v

            # Also capture sub-skill scores (e.g. pte_listening, pte_writing).
            for (test, sub), c in subskill_col.items():
                t = cells.get(c, "").strip()
                m3 = re.match(r"^([0-9]+(?:\.[0-9]+)?)$", t)
                if not m3:
                    continue
                v = float(m3.group(1))
                if test == "pte" and not (10 <= v <= 90):
                    continue
                if test == "toefl" and not (0 <= v <= 120):
                    continue
                row_data[f"{test}_{sub}"] = v

            if row_data:
                out[ielts_val] = row_data
        return out
    except Exception as exc:  # noqa: BLE001 — never break extraction here
        log.debug("_parse_equivalence_table failed: %s", exc)
        return {}


# Program-level column priority: higher number = prefer this column.
# "Bachelor and all Postgraduate programs" → priority 5 (wins over Diploma etc.)
_PROG_LEVEL_PRIORITY: list[tuple[re.Pattern[str], int]] = [
    (re.compile(r"\bpostgraduate\b|\bmaster\b|\bmba\b", re.I), 5),
    (re.compile(r"\bbachelor\b", re.I), 4),
    (re.compile(r"\bdiploma\b", re.I), 3),
    (re.compile(r"\bassociate\b|\beap\s*2\b|\bfoundation\s*2\b", re.I), 2),
    (re.compile(r"\bfoundation\b|\beap\b|\benglish\s+for\s+academic\b", re.I), 1),
]
_TEST_ROW_LABELS = re.compile(r"\b(ielts|pte|toefl|cambridge|cae|duolingo|det)\b", re.I)


def _parse_ielts_skill_table(soup: BeautifulSoup) -> dict[str, float]:
    """Parse explicit IELTS tables with one column per language skill.

    UOW course pages use:

        English Test | Overall Score | Reading | Writing | Listening | Speaking
        IELTS Academic | 7.5 | 7.0 | 7.0 | 8.0 | 8.0

    Flattening that table to prose puts the labels before ``IELTS Academic``.
    The prose regexes intentionally look near/after the IELTS token, so they
    retain the overall but miss every sub-band. Reading the DOM columns by
    header is both more precise and independent of column order.
    """
    field_for_header = {
        "overall": "ielts_overall",
        "overall score": "ielts_overall",
        "reading": "ielts_reading",
        "writing": "ielts_writing",
        "listening": "ielts_listening",
        "speaking": "ielts_speaking",
    }

    for table in soup.find_all("table"):
        try:
            rows = table.find_all("tr")
            if len(rows) < 2:
                continue

            header_cells = rows[0].find_all(["th", "td"])
            headers = [
                re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).strip().lower()
                for cell in header_cells
            ]
            column_fields = {
                index: field_for_header[header]
                for index, header in enumerate(headers)
                if header in field_for_header
            }
            if "ielts_overall" not in column_fields.values():
                continue

            for row in rows[1:]:
                cells = row.find_all(["th", "td"])
                if not cells or not re.search(
                    r"\bielts(?:\s+academic)?\b",
                    cells[0].get_text(" ", strip=True),
                    re.I,
                ):
                    continue

                parsed: dict[str, float] = {}
                for index, field_key in column_fields.items():
                    if index >= len(cells):
                        continue
                    match = re.search(
                        r"\b([4-9](?:\.[0-9]+)?)\b",
                        cells[index].get_text(" ", strip=True),
                    )
                    if not match:
                        continue
                    value = float(match.group(1))
                    if 4 <= value <= 9:
                        parsed[field_key] = value

                subband_count = sum(
                    key in parsed
                    for key in (
                        "ielts_reading",
                        "ielts_writing",
                        "ielts_listening",
                        "ielts_speaking",
                    )
                )
                if "ielts_overall" in parsed and subband_count >= 2:
                    return parsed
        except Exception as exc:  # noqa: BLE001
            log.debug("_parse_ielts_skill_table row error: %s", exc)
    return {}


def _parse_program_level_table(soup: BeautifulSoup) -> dict[str, float]:
    """Parse tables where COLUMN HEADERS are program levels and ROW LABELS are
    test names (e.g. KBS English Entry Requirements page):

        |                  | EAP 1 | Diploma | Bachelor & Postgrad |
        | IELTS            | 5.0   | 5.5     | 6.0                 |
        | PTE Academic     | 41    | 46      | 50                  |

    Returns scores for the HIGHEST-priority program level column found.
    Overrides prose-based extraction on multi-level pages (fixes picking 5.0
    instead of 6.0 when Foundation rows appear before Bachelor rows).
    """
    for table in soup.find_all("table"):
        try:
            rows = table.find_all("tr")
            if len(rows) < 2:
                continue
            # ── Identify column headers (first row) ──────────────────────────
            header_cells = rows[0].find_all(["th", "td"])
            if len(header_cells) < 3:
                continue
            col_texts = [c.get_text(" ", strip=True) for c in header_cells]

            # ── Require at least one data row whose first cell is a test name ─
            first_data_cells = rows[1].find_all(["td", "th"])
            if not first_data_cells:
                continue
            if not _TEST_ROW_LABELS.search(first_data_cells[0].get_text(" ", strip=True)):
                continue

            # ── Score each column by program-level priority ───────────────────
            best_col = -1
            best_priority = 0
            for ci, col_text in enumerate(col_texts[1:], 1):
                for pattern, priority in _PROG_LEVEL_PRIORITY:
                    if pattern.search(col_text):
                        if priority > best_priority:
                            best_priority = priority
                            best_col = ci
                        break

            if best_col < 0 or best_priority < 3:
                continue

            # ── Extract test scores from the winning column ───────────────────
            result: dict[str, float] = {}
            for row in rows[1:]:
                cells = row.find_all(["td", "th"])
                if len(cells) <= best_col:
                    continue
                label = cells[0].get_text(" ", strip=True).lower()
                val = cells[best_col].get_text(" ", strip=True)

                if "ielts" in label:
                    m = re.search(r"([4-9](?:\.[05])?)", val)
                    if m:
                        ov = float(m.group(1))
                        if 4 <= ov <= 9:
                            result["ielts_overall"] = ov
                            # Also parse subscores: "6.0 for Speaking and Writing and 5.5 for Listening and Reading"
                            # Each "SCORE for SKILL [and SKILL]" group — stop before next number.
                            for sc_str, skills_str in re.findall(
                                r"([0-9]+(?:\.[0-9]+)?)\s+for\s+"
                                r"((?:(?:speaking|listening|reading|writing)"
                                r"(?:\s+and\s+(?![0-9])(?:speaking|listening|reading|writing))*)+)",
                                val, re.I,
                            ):
                                sc = float(sc_str)
                                if 4 <= sc <= 9:
                                    for skill_m in re.finditer(
                                        r"speaking|listening|reading|writing", skills_str, re.I
                                    ):
                                        result[f"ielts_{skill_m.group().lower()}"] = sc
                elif "pte" in label:
                    m = re.search(r"(?:score\s+of\s+)?([1-9][0-9])\b", val)
                    if m:
                        ov = float(m.group(1))
                        if 10 <= ov <= 90:
                            result["pte_overall"] = ov
                elif "toefl" in label:
                    m = re.search(r"(?:band\s+score\s+of\s+|total\s+)?(\d{2,3})\b", val)
                    if m:
                        ov = float(m.group(1))
                        if 0 <= ov <= 120:
                            result["toefl_overall"] = ov
                elif "cambridge" in label or re.search(r"\bcae\b", label):
                    m = re.search(r"(\d{3})\b", val)
                    if m:
                        ov = float(m.group(1))
                        if 140 <= ov <= 230:
                            result["cambridge_overall"] = ov

            if len(result) >= 2:
                return result
        except Exception as exc:  # noqa: BLE001
            log.debug("_parse_program_level_table row error: %s", exc)
    return {}


def _equivalence_fallback(
    html: str, results: list[ExtractionResult]
) -> list[ExtractionResult]:
    """Fill missing PTE/TOEFL/CAE/Duolingo from the page's equivalence table.

    Only fires when (a) the prose extractors found an IELTS overall,
    (b) at least one of PTE/TOEFL/CAE/Duolingo is still missing,
    (c) the page contains a parseable equivalence table whose IELTS row
    matches the extracted IELTS overall.
    """
    found = {r.field_key for r in results}
    if "ielts_overall" not in found:
        return []
    needed = {"pte_overall", "toefl_overall", "cambridge_overall", "duolingo_overall"}
    missing = needed - found
    if not missing:
        return []

    # The IELTS overall we already extracted from prose (top result wins).
    ielts_overall = next(
        (r.normalized.get("ielts_overall") for r in results
         if r.field_key == "ielts_overall" and r.normalized),
        None,
    )
    if ielts_overall is None:
        return []

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception as exc:  # noqa: BLE001
        log.debug("_equivalence_fallback: BS4 parse failed: %s", exc)
        return []

    extra: list[ExtractionResult] = []
    for table in soup.find_all("table"):
        if not _is_equivalence_table(table):
            continue
        mapping = _parse_equivalence_table(table)
        # Allow a small float tolerance (e.g. extracted 6.5 matches table 6.5).
        match_key = next(
            (k for k in mapping if abs(k - float(ielts_overall)) < 0.05),
            None,
        )
        if match_key is None:
            continue
        row = mapping[match_key]
        snippet = f"equivalence table row IELTS={match_key}"

        # Separate top-level test overalls (e.g. "pte" -> 58.0) from
        # sub-skill entries (e.g. "pte_listening" -> 50.0) that
        # _parse_equivalence_table writes when multi-column Pearson headers
        # expose individual skill bands.
        test_overalls: dict[str, float] = {}
        test_subskills: dict[str, dict[str, float]] = {}
        for key, val in row.items():
            if "_" in key:
                # Sub-skill key — group under the parent test name.
                parent = key.split("_")[0]
                test_subskills.setdefault(parent, {})[key] = val
            else:
                test_overalls[key] = val

        for test, val in test_overalls.items():
            field_key = f"{test}_overall"
            if field_key not in missing:
                continue
            # Include any sub-skill scores for this test in the normalized
            # dict so the pipeline writes them to the payload alongside
            # the overall (mirrors the convention used by _emit()).
            normalized: dict[str, float] = {field_key: val}
            normalized.update(test_subskills.get(test, {}))
            extra.append(
                ExtractionResult(
                    field_key=field_key,
                    value=val,
                    normalized=normalized,
                    confidence=0.8,  # high — direct cell read, no OCR
                    snippet=snippet,
                    method="equivalence_table",
                )
            )
            missing.discard(field_key)
        if not missing:
            break
    return extra


# Hosts whose course pages do not publish PTE requirements.  Running the
# broad Pattern-3 regex on these pages produces false positives (e.g. UOW
# pages reference "Year 11" near a generic "PTE" acronym, yielding PTE=11).
_NO_PTE_HOSTS: frozenset[str] = frozenset({
    "www.uow.edu.au",
    "uow.edu.au",
})

# SEGi's current course pages are not uniform: a number of postgraduate pages
# publish only MUET/CEFR wording, while the university's official
# ``Postgraduate Studies`` brochure gives an IELTS score for the programme.
# Keep these as exact programme rules rather than a university-wide default.
# The brochure is an official SEGi document linked from the course pages:
# https://university.segi.edu.my/brochures/Postgraduate%20Studies.pdf
#
# ODL slugs are deliberately absent.  They remain subject to the normal
# Online Mode exclusion and must not be rescued merely because their
# conventional counterpart has a brochure score.
_SEGI_PROGRAMME_IELTS: dict[str, float] = {
    # Doctoral / research programmes (brochure pp. 10-17).
    "doctor-of-philosophy-in-management": 6.0,
    "doctor-of-business-administration": 6.0,
    "phd-engineering-by-research": 5.0,
    "msc-ngineering-by-research": 5.0,  # official catalogue's historical slug
    # Postgraduate coursework / taught programmes.
    "master-of-science-in-management": 6.0,
    "master-of-accountancy": 5.5,
    "master-of-business-administration": 6.0,
    "master-of-business-administration-general-management": 6.0,
    "master-of-business-administration-general-management-2": 6.0,
    "master-of-business-administration-general-management-3": 6.0,
    "master-of-business-administration-global-business": 6.0,
    "master-of-business-administration-human-resource-management": 6.0,
    "master-of-business-administration-marketing": 6.0,
    "master-of-environmental-sustainability-with-artificial-intelligence": 5.0,
    "master-of-science-in-environmental-sustainability-with-artificial-intelligence": 5.0,
    "master-of-education": 5.0,
    "master-of-science-pharmaceutical-science": 6.0,
    "master-of-science-pharmaceutical-sciences": 6.0,
    "master-of-arts-in-corporate-communications": 6.0,
    "master-of-creative-design-management": 5.0,
    "master-of-medical-science-by-research": 5.5,
}


def is_reference_only_english_page(url: str) -> bool:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return (
        (parsed.hostname or "").lower() in {"surrey.ac.uk", "www.surrey.ac.uk"}
        and parsed.path.rstrip("/") == "/apply/international/english-language-requirements"
    )


async def extract(html: str, url: str) -> list[ExtractionResult]:
    from app.services.worcester_course_source import materialize_english, english_facts
    html = materialize_english(html, url)
    worcester = english_facts(html, url)
    if worcester:
        scores, quote = worcester
        return [ExtractionResult(
            field_key="ielts_overall", value=scores["ielts_overall"],
            normalized=scores, confidence=0.99, snippet=quote,
            method="english.worcester_selected_option")]
    from app.services.scraper.extractors.uws_facts import course_english
    uws_known, uws_english = course_english(html, url)
    if uws_known:
        return uws_english
    from urllib.parse import urlparse as _up
    _host = (_up(url).netloc or "").lower()
    if is_reference_only_english_page(url):
        # This is a conversion reference for several possible IELTS offers,
        # not an institutional admission requirement. Use the course's offer;
        # flattening these tables mixes Cambridge, TOEFL and PTE components.
        return []

    from app.services.scraper.cccu_embedded_facts import (
        extract_cccu_embedded_facts,
    )

    cccu_facts = extract_cccu_embedded_facts(html, url)
    cccu_english = cccu_facts.get("english") if cccu_facts else None
    if cccu_english:
        return [
            ExtractionResult(
                field_key="ielts_overall",
                value=cccu_english["ielts_overall"],
                normalized=cccu_english,
                confidence=0.99,
                snippet=(
                    "Standard undergraduate and postgraduate programmes: "
                    f"IELTS {cccu_english['ielts_overall']} overall"
                ),
                method="english.cccu_embedded_requirements",
            )
        ]

    from .aru_linked_english import is_course_url as _aru_url, owned_sections as _aru_sections
    if _aru_url(url):
        # ARU's foundation admissions alternatives are not the selected
        # degree's English section. A referral without scores needs linked
        # policy proof; it must not turn a foundation 5.5 into the degree score.
        sections = _aru_sections(html, url)
        text = compact(" ".join(sections))
    else:
        text = compact(html_to_text(html))
    if not text:
        return []
    text = _strip_exit_english_requirements(text)
    if not text:
        return []
    snippet = text[:500]
    # Suppress PTE extraction when:
    # 1. Per-uni YAML extraction.english.suppress_pte: true (preferred)
    # 2. Host is in the hardcoded _NO_PTE_HOSTS list
    _suppress_pte = _host in _NO_PTE_HOSTS
    if not _suppress_pte:
        try:
            from app.services.scraper.config.context import get_uni_config as _get_et_cfg
            _et_uni = _get_et_cfg()
            if _et_uni is not None:
                _et_en = getattr(_et_uni.extraction, "english", None)
                if _et_en is not None and getattr(_et_en, "suppress_pte", False):
                    _suppress_pte = True
        except Exception:
            pass
    ielts_values = _ielts(text)
    ielts_heading = _ENGLISH_SUBTEST_REQUIREMENT_RE.search(text)
    ielts_quote = (ielts_heading.group(0) if ielts_values and ielts_heading
                   and ielts_values.get("overall") == float(ielts_heading.group(1))
                   and ielts_values.get("listening") == float(ielts_heading.group(2))
                   else _ielts_evidence_quote(text, ielts_values))
    results: list[ExtractionResult] = [
        *_emit("ielts", ielts_values, ielts_quote),
        *(_emit("pte", _pte(text), snippet) if not _suppress_pte else []),
        *_emit("toefl", _toefl(text), snippet),
        *_emit("cambridge", _cambridge(text), snippet),
        *_emit("duolingo", _duolingo(text), snippet),
    ]
    # Apply a verified SEGi programme rule only when the course page itself
    # yielded no IELTS result.  This preserves an explicit course-page score
    # if the catalogue changes while recovering pages that currently expose
    # only MUET/CEFR prose.  Exact slugs and an exact official host guard keep
    # this from becoming a universal institutional default.
    if not any(r.field_key == "ielts_overall" for r in results):
        _path_slug = (_up(url).path.rstrip("/").rsplit("/", 1)[-1]).lower()
        _host = (_up(url).netloc or "").lower()
        _segi_score = (
            _SEGI_PROGRAMME_IELTS.get(_path_slug)
            if _host in {"university.segi.edu.my", "www.segi.edu.my"}
            else None
        )
        if _segi_score is not None:
            results.append(
                ExtractionResult(
                    field_key="ielts_overall",
                    value=_segi_score,
                    normalized={"ielts_overall": _segi_score},
                    confidence=0.92,
                    snippet=(
                        "SEGi official Postgraduate Studies brochure programme "
                        f"mapping: IELTS {_segi_score:.1f}"
                    ),
                    method="segi_programme_rule",
                )
            )
    # Explicit per-skill tables are more authoritative than flattened prose.
    # In particular, UOW places the header row before the IELTS data row, so
    # the prose parser sees the overall but cannot associate the four scores
    # with their labels.
    try:
        soup = BeautifulSoup(html, "html.parser")
        skill_data = _parse_ielts_skill_table(soup)
        if skill_data:
            results = [r for r in results if r.field_key != "ielts_overall"]
            results.append(
                ExtractionResult(
                    field_key="ielts_overall",
                    value=skill_data["ielts_overall"],
                    normalized=skill_data,
                    confidence=0.98,
                    snippet=f"IELTS skill table → {skill_data}",
                    method="ielts_skill_table",
                )
            )
    except Exception as exc:  # noqa: BLE001
        log.debug("ielts_skill_table failed: %s", exc)

    # ── Program-level table: override prose results when the page has a table
    # with program-level column headers (Foundation | Diploma | Bachelor |
    # Postgraduate).  Prose extraction on such pages picks the first/lowest
    # row value (e.g. IELTS 5.0 for Foundation) instead of the target level
    # (6.0 for Bachelor+Postgraduate).  The table parser selects the
    # highest-priority column and overrides any already-extracted values.
    try:
        soup = BeautifulSoup(html, "html.parser")
        level_data = _parse_program_level_table(soup)
        if level_data:
            # Group level_data by test prefix (ielts, pte, toefl, cambridge).
            # Each test gets ONE ExtractionResult with all its band scores in
            # normalized — matching the convention established by _emit().
            test_groups: dict[str, dict[str, float]] = {}
            for field_key, val in level_data.items():
                prefix = field_key.split("_")[0]  # "ielts", "pte", …
                test_groups.setdefault(prefix, {})[field_key] = val

            # Drop existing results for any field now covered by the table.
            dominated = set(level_data.keys())
            results = [r for r in results if r.field_key not in dominated]

            for prefix, fields in test_groups.items():
                overall_key = f"{prefix}_overall"
                results.append(
                    ExtractionResult(
                        field_key=overall_key,
                        value=fields.get(overall_key),
                        normalized=fields,        # includes subscores
                        confidence=0.9,
                        snippet=f"program-level table → {fields}",
                        method="program_level_table",
                    )
                )
            log.debug(
                "english_test: program_level_table overrode %s → %s",
                dominated, level_data,
            )
    except Exception as exc:  # noqa: BLE001
        log.debug("program_level_table failed: %s", exc)

    # Last-resort: equivalence-table lookup for tests not captured by prose.
    results.extend(_equivalence_fallback(html, results))

    # ── Per-uni english.test_blocklist (opt-in via YAML) ────────────────────
    # Drop any extracted result whose field_key starts with a blocklisted
    # test prefix (e.g. blocklist=["kite", "duolingo"] drops kite_overall and
    # duolingo_overall). Empty list (default) = no-op.
    try:
        from app.services.scraper.config.context import get_uni_config
        cfg = get_uni_config()
        if cfg is not None:
            blocklist_raw = cfg.extraction.english.test_blocklist or []
            if blocklist_raw:
                blocklist = {b.strip().lower() for b in blocklist_raw if b and b.strip()}
                before = len(results)
                results = [
                    r for r in results
                    if r.field_key.split("_", 1)[0].lower() not in blocklist
                ]
                if len(results) != before:
                    log.info(
                        "english_test.blocklist: dropped %d result(s) matching %s",
                        before - len(results), sorted(blocklist),
                    )
    except Exception as exc:  # noqa: BLE001
        log.debug("english_test.blocklist failed (ignored): %s", exc)

    return results
