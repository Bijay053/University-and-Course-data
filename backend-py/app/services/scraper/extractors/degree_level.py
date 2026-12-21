"""Degree-level extractor.

Mirrors the Node implementation that gates `auto_publish_status`: a course
without a degree level can never be auto-published, so the review table
shows "--" in the Level column and the row is permanently stuck in
`pending_review`.

Strategy:
1. Course-name regex (highest confidence — the title nearly always says it).
2. Page-text regex against an explicit "Degree level" / "Award" / "Qualification"
   line if the title was inconclusive.
3. AQF-level pattern (Australian Qualifications Framework) maps numeric AQF
   levels to their canonical degree names — common on AU university pages
   (e.g. asahe.edu.au shows "AQF Level 7" for a Bachelor's).

Output is written to ``payload['degree_level']`` so it lands directly in
the ``scraped_courses.degree_level`` column via stage_course's payload-merge.
"""
from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urlsplit

from app.services.scraper.extractors.base import ExtractionResult

field_key = "degree_level"

# Canonical degree level values accepted by the system.
# Any value NOT in this set is rejected at the staging chokepoint and
# re-inferred from the course name.  Keeping this in one place avoids the
# guard and the classifier drifting out of sync.
CANONICAL_DEGREE_LEVELS: frozenset[str] = frozenset({
    "Bachelor's",
    "Bachelor of Medicine",
    "MBChB",
    "Master's",
    "Doctorate",
    "Graduate Certificate",
    "Graduate Diploma",
    "Associate Degree",
    "Advanced Diploma",
    "Diploma",
    "Certificate",
    "Foundation",
})

# Order matters: more specific patterns must come first so e.g. "Graduate
# Certificate" is not matched by the looser "certificate" rule.
# Graduate Diploma and Graduate Certificate are DIFFERENT qualifications:
#   Graduate Diploma  ≈ 1 year (AQF 8 / NZQF 7)
#   Graduate Certificate ≈ 6 months (AQF 8 / NZQF 7)
# Both are AQF/NZQF level 8 so we cannot distinguish from a numeric level
# alone — rely on the name pattern instead.
_NAME_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # ── Doctorate ────────────────────────────────────────────────────────────
    # EdD (Doctor of Education), DBA (Doctor of Business Administration) added.
    (re.compile(r"\b(doctor(ate)?|ph\.?d|d\.?phil|ed\.?d|dba)\b", re.IGNORECASE), "Doctorate"),
    # UK clinical/professional doctorate abbreviations fused into a single
    # token — none of these contain the substring "doctor" so the pattern
    # above never matches them (real bug: QMUL DClinDent / DClinPsy pages
    # left degree_level blank, which made the fee sanity check fall back to
    # the generic default range and flag the legitimate ~£66k/yr clinical
    # doctorate fee as a critical false positive).
    #   DClinDent   = Doctor of Clinical Dentistry
    #   DClinPsy(chol) = Doctor of Clinical Psychology
    #   EngD        = Doctor of Engineering
    #   DProf       = Doctor of Professional Studies
    #   DrPH        = Doctor of Public Health
    #   PsyD        = Doctor of Psychology
    #   Prof Doc    = Professional Doctorate
    (re.compile(
        r"\bd\s*clin\w*\b|\beng\s*d\b|\bd\s*prof\b|\bdr\s*ph\b|"
        r"\bpsy\s*d\b|\bprof\.?\s*doc\b",
        re.IGNORECASE,
    ), "Doctorate"),
    # ── Dual-award UG/Integrated Master's (e.g. "BSc / MSci", "MEng/BEng") ──
    # Primary undergraduate entry route is Bachelor's (3 years full-time).
    (re.compile(
        r"(?:\b(?:b\.?sc|b\.?eng|b\.?a)\b[^/\n]{0,18}/\s*(?:m\.?sci|m\.?eng|m\.?a)\b"
        r"|\b(?:m\.?sci|m\.?eng)\b[^/\n]{0,12}/\s*(?:b\.?sc|b\.?eng)\b)",
        re.IGNORECASE,
    ), "Bachelor's"),
    # ── Combined Master's + PGCert/PGDip (e.g. "MSc/PGCert", "MSc ... / PGCert ...", "PGDip/... LLM") ──
    # Master's is the primary award when paired with exit/intermediate PG awards in either order.
    (re.compile(
        r"(?:\b(?:m\.?sc|m\.?a|ll\.?m|mba|m\.?eng|m\.?res|m\.?arch)\b[^\n]{0,120}\b(?:pg\s*(?:cert|dip)|postgraduate\s+(?:certificate|diploma)|graduate\s+(?:certificate|diploma))\b"
        r"|\b(?:pg\s*(?:cert|dip)|postgraduate\s+(?:certificate|diploma)|graduate\s+(?:certificate|diploma))\b[^\n]{0,120}\b(?:m\.?sc|m\.?a|ll\.?m|mba|m\.?eng|m\.?res|m\.?arch)\b)",
        re.IGNORECASE,
    ), "Master's"),
    # ── Graduate Diploma / Certificate ───────────────────────────────────────
    (re.compile(r"\bgraduate\s+diploma\b", re.IGNORECASE), "Graduate Diploma"),
    (re.compile(r"\bgraduate\s+certificate\b", re.IGNORECASE), "Graduate Certificate"),
    # A Postgraduate Diploma (AQF 8, 1 year) ≠ Graduate Certificate (6 months).
    (re.compile(r"\bpostgraduate\s+diploma\b", re.IGNORECASE), "Graduate Diploma"),
    (re.compile(r"\bpostgraduate\s+certificate\b", re.IGNORECASE), "Graduate Certificate"),
    # UK-specific abbreviations — must precede the bare "\bdiploma\b" and
    # "\bcertificate\b" catch-alls below so "PGDip Business" is not mis-classified
    # as a plain "Diploma" and "PGCE Primary" is not left unclassified.
    #   PGCE  = Postgraduate Certificate in Education (UK teacher training)
    #   PGDip = Postgraduate Diploma
    #   PGCert = Postgraduate Certificate
    #   GradCert / GradDip = Ulster-style Graduate Certificate / Diploma
    #   AdvCert / AdvDip   = Ulster Advanced Certificate / Diploma (level 6-7 PG awards)
    (re.compile(r"\bPGCE\b|\bPGCLTHE\b", re.IGNORECASE), "Graduate Certificate"),
    (re.compile(r"\bPG\s*Dip\b|\bPGDip\b", re.IGNORECASE), "Graduate Diploma"),
    (re.compile(r"\bPG\s*Cert\b|\bPGCert\b", re.IGNORECASE), "Graduate Certificate"),
    (re.compile(r"\bGrad\s*Dip\b|\bGradDip\b", re.IGNORECASE), "Graduate Diploma"),
    (re.compile(r"\bGrad\s*Cert\b|\bGradCert\b", re.IGNORECASE), "Graduate Certificate"),
    (re.compile(r"\bAdv\s*Dip\b|\bAdvDip\b", re.IGNORECASE), "Graduate Diploma"),
    (re.compile(r"\bAdv\s*Cert\b|\bAdvCert\b", re.IGNORECASE), "Graduate Certificate"),
    # ── Pathway / Pre-Master's / Pre-Bachelor / Foundation preparation ───────
    # Must precede Master's / Bachelor's so "Pre-masters in Business" is never
    # mislabelled as a full Master's degree.
    (re.compile(
        r"\b(?:pre[- ]?master'?s?|pre[- ]?bachelor'?s?|pre[- ]?sessional|"
        r"international\s+foundation(?:\s+(?:year|programme|program|diploma))?|"
        r"foundation\s+pathway|university\s+pathway)\b",
        re.IGNORECASE,
    ), "Foundation"),
    # ── Master's (including UK integrated master's awards) ───────────────────
    # Integrated master's: MNurse, MNursing, MEng, MPharm, MSci, MChem, MPhys,
    # MMath, MBiol, MDes, MArts, MArch, MComp, MLaw, MOst, MChiro, MOptom.
    (re.compile(
        r"\b(master('?s)?|mba|m\.?sc|m\.?eng|m\.?ed|m\.?phil|m\.?res|m\.?arch"
        r"|m\.?pharm|m\.?nurs(?:e|ing)|m\.?chem|m\.?phys|m\.?math|m\.?biol"
        r"|m\.?arts|m\.?comp|m\.?ost|m\.?chiro|m\.?optom"
        r"|m\.?ph|ll\.?m|m\.?law|m\.?a|mfa|macc|mpa|mdes|msci|m\.?mus|m\.?f\.?a|m\.?pa|m\.?pp|m\.?des|m\.?fin|m\.?com|m\.?sw|m\.?div|m\.?th|m\.?litt|m\.?st|m\.?clin\w*|m\.?med\w*|m\.?surg|m\.?vet\w*|m\.?prof|m\.?tech|m\.?bus|m\.?plan|m\.?la|m\.?psych|m\.?couns|m\.?teach|m\.?app\w*)\b",
        re.IGNORECASE,
    ), "Master's"),
    (re.compile(r"\bintegrated\s+masters?\b", re.IGNORECASE), "Master's"),
    # ── Bachelor of Medicine (MBChB / MBBS / BMBS) ───────────────────────────
    (re.compile(r"\b(?:mbchb|mb\s*chb)\b", re.IGNORECASE), "MBChB"),
    (re.compile(r"\b(?:mbbs|mb\s*bs|bmbs|bm\s*bs|mb\s*bch|bm\s*bch)\b", re.IGNORECASE), "Bachelor of Medicine"),
    # ── Bachelor's ───────────────────────────────────────────────────────────
    # UK nursing/midwifery/law abbreviations added:
    #   BNurs = Bachelor of Nursing
    #   BMid  = Bachelor of Midwifery
    #   LLB   = Bachelor of Laws
    # Foundation Degrees (FdA / FdSc) and Higher Nationals (HNC / HND) also
    # mapped to Bachelor's level per institution convention.
    (re.compile(r"\b(b\.?nurs|b\.?mid)\b", re.IGNORECASE), "Bachelor's"),
    (re.compile(r"\bll\.?b\b", re.IGNORECASE), "Bachelor's"),
    # Foundation Degrees — long forms used by Wolverhampton and other UK universities:
    #   "Fd (Arts) Early Years Services"  → Bachelor's
    #   "Fd (Science) Sports Coaching"    → Bachelor's
    #   "Foundation Degree in ..."        → Bachelor's
    # The short abbreviations FdA / FdSc are kept below as a fallback.
    (re.compile(r"\bfd\s*\(\s*arts?\s*\)", re.IGNORECASE), "Bachelor's"),
    (re.compile(r"\bfd\s*\(\s*sci(?:ence)?\s*\)", re.IGNORECASE), "Bachelor's"),
    (re.compile(r"\bfoundation\s+degree\b", re.IGNORECASE), "Bachelor's"),
    (re.compile(r"\bfd(?:a|sc|eng)\b", re.IGNORECASE), "Bachelor's"),  # FdA, FdSc
    # Bare "Fd" prefix used by some UK universities (e.g. Canterbury Christ
    # Church) for Foundation Degrees when the subject name follows directly:
    # "Fd Childhood, Youth & Communities".  Must come after the FdA/FdSc rule
    # so the more-specific abbreviations still take precedence.
    (re.compile(r"\bfd\b", re.IGNORECASE), "Bachelor's"),        # bare Fd
    (re.compile(r"\bhn[cd]\b", re.IGNORECASE), "Bachelor's"),   # HNC, HND
    (re.compile(r"\bhtq\b|\bhigher\s+technical\s+qualification\b", re.IGNORECASE), "Bachelor's"),  # HTQ (UK Level 4-5)
    # CertHE (Certificate of Higher Education) — UK Level 4 qualification,
    # equivalent to the first year of a bachelor's programme.  Treated as
    # Bachelor's so that undergraduate fee / IELTS defaults apply correctly.
    (re.compile(r"\bcert\s*he\b", re.IGNORECASE), "Bachelor's"),  # CertHE
    # Existing broad bachelor patterns — BSc (Hons) style covered by b\.?sc;
    # BHons added explicitly for courses whose title leads with the honours tag.
    # BBA (Bachelor of Business Administration) and BSW (Bachelor of Social Work)
    # and BSN (Bachelor of Science in Nursing) added for US/UK university patterns.
    # BDes = Bachelor of Design (Ulster / Wolverhampton / many UK art schools)
    # BMus = Bachelor of Music
    # MBBS = Bachelor of Medicine, Bachelor of Surgery (UK 5-year medical UG degree)
    (re.compile(r"\b(bachelor('?s)?|b\.?sc|b\.?eng|b\.?ed|b\.?a|b\.?bus|bba|bsw|bsn|b\.?des|b\.?mus|b\.?fa|b\.?com|b\.?tech|b\.?arch|b\.?psych|mbbs)\b", re.IGNORECASE), "Bachelor's"),
    (re.compile(r"\bb\.?hons?\b", re.IGNORECASE), "Bachelor's"),
    # Top-up degrees (e.g. "Business Management (Top-up)", "Accounting Top-Up")
    # are final-year undergraduate Bachelor's completion routes.
    (re.compile(r"\btop[- ]?up\b", re.IGNORECASE), "Bachelor's"),
    # Standalone Foundation Year / Foundation Certificate / International Year One
    # (placed AFTER Bachelor's/Master's so "BSc (Hons) ... with Foundation Year"
    # remains Bachelor's while standalone "Foundation Year (...)" becomes Foundation).
    (re.compile(r"\b(?:foundation\s+year|international\s+year\s+(?:one|1))\b", re.IGNORECASE), "Foundation"),
    # ── Sub-degree ───────────────────────────────────────────────────────────
    (re.compile(r"\bassociate\s+degree\b", re.IGNORECASE), "Associate Degree"),
    (re.compile(r"\badvanced\s+diploma\b", re.IGNORECASE), "Advanced Diploma"),
    (re.compile(r"\bdiploma\b", re.IGNORECASE), "Diploma"),
    # "Cert" — standalone abbreviation for Certificate used by UCLan/Lancashire
    # and other UK universities (e.g. hero-banner badge "Cert", JSON-LD name
    # "Astronomy, Cert").  Must come AFTER \bPGCert\b (line ~70) so that
    # Postgraduate Certificates are classified correctly first.
    (re.compile(r"\bCert\b"), "Certificate"),
    (re.compile(r"\b(?:celta|delta)\b", re.IGNORECASE), "Certificate"),
    (re.compile(r"\bcertificate\b", re.IGNORECASE), "Certificate"),
)

# AQF (Australian Qualifications Framework) numeric level → degree name.
# Source: https://www.aqf.edu.au/aqf-levels — official AU mapping.
_AQF_LEVEL_TO_DEGREE: dict[str, str] = {
    "1": "Certificate",
    "2": "Certificate",
    "3": "Certificate",
    "4": "Certificate",
    "5": "Diploma",
    "6": "Advanced Diploma",
    "7": "Bachelor's",
    "8": "Graduate Certificate",
    "9": "Master's",
    "10": "Doctorate",
}

_AQF_RE = re.compile(r"\bAQF\s*Level\s*(\d{1,2})\b", re.IGNORECASE)

# Page-text rule: scan for an explicit qualification line. Limited to a
# narrow window of the page text so we don't accidentally pick up "bachelor"
# from prose about other programs.
_PAGE_LABELS = re.compile(
    r"(?:degree\s+level|award|qualification|level\s+of\s+study)\s*[:\-]\s*([^\n<]{3,80})",
    re.IGNORECASE,
)

# Strip HTML tags cheaply for body-text scanning. Real parser is overkill —
# we only need rough text proximity for the AQF / label rules.
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _strip_tags(html: str) -> str:
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", html or ""))


def _classify_text(text: str, patterns: Iterable[tuple[re.Pattern[str], str]]) -> str | None:
    for pattern, label in patterns:
        if pattern.search(text):
            return label
    return None


def classify_degree_level(course_name: str, page_text: str = "") -> tuple[str | None, str, str | None]:
    """Return (degree_level, method, snippet).

    ``method`` is one of ``name``, ``aqf``, ``label``, ``unknown`` so the
    caller can record provenance. Pure helper — no I/O — so unit tests can
    pin behavior without mocking.
    """
    name = (course_name or "").strip()
    if name:
        hit = _classify_text(name, _NAME_PATTERNS)
        if hit:
            return hit, "name", name[:200]

    plain = _strip_tags(page_text)

    aqf_match = _AQF_RE.search(plain)
    if aqf_match:
        level = aqf_match.group(1)
        degree = _AQF_LEVEL_TO_DEGREE.get(level)
        if degree:
            start = max(0, aqf_match.start() - 30)
            return degree, "aqf", plain[start : aqf_match.end() + 30].strip()

    label_match = _PAGE_LABELS.search(plain)
    if label_match:
        line = label_match.group(1)
        hit = _classify_text(line, _NAME_PATTERNS)
        if hit:
            return hit, "label", label_match.group(0)[:200]

    # Strategy 4: page-lead scan — degree abbreviation at the very start of the
    # stripped page text (first 150 chars, no label required).  Catches UK
    # universities like ARU where the qualification (e.g. "BEng (Hons)") is
    # the first content element before any explicit "Degree level:" label, e.g.:
    #   "BEng (Hons) With placement With foundation year 5 years part-time …"
    page_lead = plain.lstrip()[:150]
    hit = _classify_text(page_lead, _NAME_PATTERNS)
    if hit:
        return hit, "page_lead", page_lead.strip()[:150]

    # Strategy 5: body-qualification scan — search full page text for a
    # pattern "[DegreeQualifier] [course_name]".  Handles CMS / JS frameworks
    # (e.g. Roehampton) that dynamically strip the degree prefix from <title>
    # so the title becomes "AI and Digital Media" instead of
    # "MA AI and Digital Media", but the qualifier still appears in the page
    # body (e.g. "MA AI and Digital Media is a studio-based …").
    if name:
        _escaped = re.escape(name)
        _body_qual_re = re.compile(
            r"\b(MA|MSc|MBA|MArch|MRes|MPhil|MEng|MEd|MLaw|LLM|MFA|MDes"
            r"|MComp|MChem|MPhys|MMath|MSocSc"
            r"|BSc|BA|BEng|BEd|BArts|BNurs|BBus|BBA|BSW|BArch"
            r"|PGCert|PGDip|PGCE|Graduate\s+Certificate|Graduate\s+Diploma"
            r"|PhD|DPhil|DBA|EdD)\b"
            r"(?:\s+\([Hh]ons?\))?"
            # Allow optional preposition: "MA in AI…", "BSc of Computing…"
            r"\s+(?:(?:in|of|for|by|with|on)\s+)?"
            + _escaped,
            re.IGNORECASE,
        )
        _body_m = _body_qual_re.search(plain)
        if _body_m:
            _qual = _body_m.group(1)
            _hit = _classify_text(_qual, _NAME_PATTERNS)
            if _hit:
                return _hit, "body_qual", _body_m.group(0)[:120]

    return None, "unknown", None


def _from_aru_course_page(html: str, url: str) -> tuple[str | None, str, str | None]:
    """Read the current ARU course's award, not admissions or related courses."""
    parts = urlsplit(url)
    if (parts.hostname not in {"aru.ac.uk", "www.aru.ac.uk"}
            or not re.fullmatch(r"/study/(?:undergraduate|postgraduate)/[^/]+/?", parts.path)):
        return None, "unknown", None
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    heading = soup.select_one("h1#course-page-title")
    if heading is None:
        return None, "unknown", None
    name = heading.get_text(" ", strip=True)
    if not name:
        return None, "unknown", None

    awards = []
    for panel in soup.select("dl.utopian-course-options__list"):
        for label in panel.find_all("dt"):
            if label.get_text(" ", strip=True).casefold() != "award":
                continue
            value = label.find_next_sibling("dd")
            if value is not None:
                award = value.get_text(" ", strip=True)
                # A combined award is not one selected qualification.
                if re.search(r"[,/]|\band\b", award, re.I):
                    return None, "ambiguous", None
                level = _classify_text(award, _NAME_PATTERNS)
                if level:
                    awards.append((level, award))
    if awards:
        if len({level for level, _ in awards}) == 1:
            return awards[0][0], "aru_award", f"Award {awards[0][1]}"[:200]
        return None, "ambiguous", None

    # Some ARU undergraduate panels have no Award row; their course-owned
    # <title> ends with an explicit award such as "- BSc (Hons) - ARU".
    # ARU also inserts "degree" or "degree course" after the H1 on some pages.
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    title_match = re.fullmatch(
        re.escape(name) + r"(?: degree(?: course)?)? - (.+) - ARU",
        title, flags=re.I,
    )
    if not title_match:
        return None, "unknown", None
    suffix = title_match.group(1)
    if re.search(r"[,/]|\band\b", suffix, re.I):
        return None, "ambiguous", None
    segments = [segment.strip() for segment in suffix.split(" - ")]
    levels = [_classify_text(segment, _NAME_PATTERNS) for segment in segments]
    if levels and all(level is not None and level == levels[0] for level in levels):
        return levels[0], "aru_title_award", suffix[:200]
    if len({level for level in levels if level is not None}) > 1:
        return None, "ambiguous", None
    return None, "unknown", None


def _from_ltu_banner(html: str) -> tuple[str | None, str, str | None]:
    """Leeds Trinity University banner-title structural extractor.

    Mirrors ``course_name._from_ltu_banner``: LTU pages split the degree
    title into three sibling elements inside ``div.banner-title-box``:

        <div class="banner-title__lead">Undergraduate</div>
        <h1 class="banner-title__main">Nursing (Mental Health)</h1>
        <div class="banner-title__sub">BSc (Hons)</div>

    Neither the name-based nor page-lead/body-qual strategies in
    ``classify_degree_level`` see the "BSc (Hons)" award text reliably —
    it sits in a sibling div, not the H1, and often falls outside the
    150-char page_lead window because of preceding nav/header text. This
    pre-pass reads ``banner-title__sub`` (award, e.g. "BSc (Hons)") for
    primary classification, falling back to ``banner-title__lead``
    (level, e.g. "Undergraduate"/"Postgraduate") mapped directly.

    Returns (degree_level, method, snippet) matching
    ``classify_degree_level``'s shape.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover
        return None, "unknown", None

    soup = BeautifulSoup(html, "html.parser")
    main = soup.select_one("h1.banner-title__main")
    if not main:
        return None, "unknown", None
    box = main.find_parent(class_="banner-title-box") or main.find_parent()
    if not box:
        return None, "unknown", None
    sub_el = box.select_one(".banner-title__sub")
    lead_el = box.select_one(".banner-title__lead")

    if sub_el:
        award = sub_el.get_text(" ", strip=True)
        hit = _classify_text(award, _NAME_PATTERNS)
        if hit:
            return hit, "ltu_banner_award", award[:200]

    if lead_el:
        lead = lead_el.get_text(" ", strip=True).lower()
        _LTU_LEVEL_MAP: dict[str, str] = {
            "undergraduate": "Bachelor's",
            "postgraduate": "Master's",
        }
        mapped = _LTU_LEVEL_MAP.get(lead)
        if mapped:
            return mapped, "ltu_banner_level", lead_el.get_text(" ", strip=True)[:200]

    return None, "unknown", None


def _from_bcu_panel(html: str) -> tuple[str | None, str, str | None]:
    """BCU-specific degree-level extractor: reads the 'Award' field from
    the structured course facts panel ``div.course__key-info__inner``.

    BCU course pages show two related fields in the panel:
        Award: BA (Hons) / BSc (Hons) / MSc / PhD / MBA / HND / …
        Level: Foundation / Undergraduate / Postgraduate Taught / Postgraduate Research

    Strategy: try 'Award' first (most specific), fall back to 'Level'
    with a BCU-specific Level→canonical mapping.  Returns (degree, method,
    snippet) matching the shape of ``classify_degree_level``.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover
        return None, "unknown", None

    soup = BeautifulSoup(html, "html.parser")
    panel = soup.select_one("div.course__key-info__inner")
    if not panel:
        return None, "unknown", None

    award: str | None = None
    level: str | None = None
    for li in panel.select("li"):
        title_el = li.select_one("span.title")
        value_el = li.select_one("span.value")
        if not title_el or not value_el:
            continue
        key = title_el.get_text(strip=True).lower()
        val = value_el.get_text(strip=True)
        if key == "award":
            award = val
        elif key == "level":
            level = val

    # Primary: classify the Award field (BA (Hons), MSc, PhD, HND, etc.)
    if award:
        hit = _classify_text(award, _NAME_PATTERNS)
        if hit:
            return hit, "bcu_panel_award", award[:200]

    # Secondary: map BCU's Level descriptor to canonical degree_level.
    # BCU uses plain English descriptions, not abbreviations.
    _BCU_LEVEL_MAP: dict[str, str] = {
        "foundation": "Foundation",
        "undergraduate": "Bachelor's",
        "postgraduate taught": "Master's",
        "postgraduate research": "Doctorate",
        "professional": "Master's",
    }
    if level:
        mapped = _BCU_LEVEL_MAP.get(level.lower().strip())
        if mapped:
            return mapped, "bcu_panel_level", level[:200]

    return None, "unknown", None


def _academic_level_from_degree(degree: str) -> str | None:
    """Academic level is settings-backed and resolved at persistence time."""
    return None


async def extract(html: str, url: str, course_name: str | None = None) -> list[ExtractionResult]:
    # The pipeline doesn't pass ``course_name`` directly — by the time this
    # extractor runs the course-name extractor has populated payload, but
    # extractors are independent so we re-derive a best-effort name from
    # the <title> tag if needed.
    #
    # BCU structural pre-pass — reads 'Award' (BA (Hons)/MSc/PhD/…) directly
    # from the course facts panel div.course__key-info__inner, falling back
    # to the 'Level' descriptor (Undergraduate/Postgraduate Taught/…).
    # Runs before generic text classification to prevent degree-level noise
    # from other-course listings, nav text, or page prose.
    _aru_degree, _aru_method, _aru_snippet = _from_aru_course_page(html, url)
    if _aru_degree:
        return [ExtractionResult(
            field_key=field_key,
            value=_aru_degree,
            normalized={"degree_level": _aru_degree},
            confidence=0.95,
            method=f"degree_level:{_aru_method}",
            snippet=_aru_snippet,
        )]
    if _aru_method == "ambiguous":
        return []

    _bcu_degree, _bcu_method, _bcu_snippet = _from_bcu_panel(html)
    if _bcu_degree:
        results: list[ExtractionResult] = [
            ExtractionResult(
                field_key=field_key,
                value=_bcu_degree,
                normalized={"degree_level": _bcu_degree},
                confidence=0.97,
                method=f"degree_level:{_bcu_method}",
                snippet=_bcu_snippet,
            )
        ]
        _acad = _academic_level_from_degree(_bcu_degree)
        if _acad:
            results.append(ExtractionResult(
                field_key="academic_level",
                value=_acad,
                normalized={"academic_level": _acad},
                confidence=0.82,  # structural derivation — lower than Gemini (0.9+)
                method="degree_level:derived_academic_level",
                snippet=f"academic_level derived from degree_level={_bcu_degree!r}",
            ))
        return results

    # Leeds Trinity structural pre-pass — reads the award/level text from
    # the banner-title-box sibling divs (see _from_ltu_banner docstring).
    # Runs before generic text classification for the same reason as the
    # BCU pre-pass: the award text is not reliably visible to the name- or
    # page-lead-based heuristics on this CMS.
    _ltu_degree, _ltu_method, _ltu_snippet = _from_ltu_banner(html)
    if _ltu_degree:
        results = [
            ExtractionResult(
                field_key=field_key,
                value=_ltu_degree,
                normalized={"degree_level": _ltu_degree},
                confidence=0.95,
                method=f"degree_level:{_ltu_method}",
                snippet=_ltu_snippet,
            )
        ]
        _acad = _academic_level_from_degree(_ltu_degree)
        if _acad:
            results.append(ExtractionResult(
                field_key="academic_level",
                value=_acad,
                normalized={"academic_level": _acad},
                confidence=0.82,
                method="degree_level:derived_academic_level",
                snippet=f"academic_level derived from degree_level={_ltu_degree!r}",
            ))
        return results

    name = course_name or _title_from_html(html) or ""
    degree, method, snippet = classify_degree_level(name, html)
    if not degree:
        return []
    confidence = {"name": 0.9, "aqf": 0.8, "label": 0.75, "page_lead": 0.65}.get(method, 0.5)
    results = [
        ExtractionResult(
            field_key=field_key,
            value=degree,
            normalized={"degree_level": degree},
            confidence=confidence,
            method=f"degree_level:{method}",
            snippet=snippet,
        )
    ]
    # Co-derive academic_level from the degree_level classification.
    # This fills the field for universities where Gemini is skipped by
    # the gemini_gate cost-optimisation pass (e.g. Sheffield).  Gemini
    # results (confidence ≥ 0.9) will always override this when they run.
    _acad = _academic_level_from_degree(degree)
    if _acad:
        results.append(ExtractionResult(
            field_key="academic_level",
            value=_acad,
            normalized={"academic_level": _acad},
            confidence=0.82,  # below Gemini threshold so Gemini always wins
            method="degree_level:derived_academic_level",
            snippet=f"academic_level derived from degree_level={degree!r}",
        ))
    return results


_TITLE_RE = re.compile(r"<title[^>]*>([^<]{1,300})</title>", re.IGNORECASE)


def _title_from_html(html: str) -> str | None:
    if not html:
        return None
    m = _TITLE_RE.search(html)
    return m.group(1).strip() if m else None
