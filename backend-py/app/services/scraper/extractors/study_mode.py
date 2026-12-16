"""Study-mode extractor (On Campus / Online / Blended / Mixed Mode).

Mirrors the Node implementation. The Review table renders the column from
``scraped_courses.study_mode``; without this extractor the column shows
"--" for every row.

Strategy is deliberately simple: scan the page text for any of a small
canonical vocabulary. Order of the patterns encodes precedence — Blended
beats On Campus when both are mentioned, because a course offered in both
modes is what "Blended" actually means.
"""
from __future__ import annotations

import re
import json
import urllib.parse

from bs4 import BeautifulSoup

from app.services.scraper.extractors.base import ExtractionResult

field_key = "study_mode"

# Higher-priority modes first (they imply on-campus + online both exist).
# Match Node's review-engine.ts vocabulary plus AU-specific phrasing.
# "On campus" includes the AU "onshore" idiom (CRICOS courses commonly
# describe overseas-student delivery as "Onshore - required to attend
# on campus"). "% online" appearing alongside any on-campus signal is a
# Blended marker even without the literal word "blended".
# Explicit primary online / distance-learning programme declarations.
# Checked BEFORE Blended heuristics so an online/distance programme that
# mentions a single residential / face-to-face block or "flexible" study
# is classified as Online (not Blended) and excluded for international visas.
_PRIMARY_ONLINE_DISTANCE_RE = re.compile(
    r"\b(?:"
    r"(?:is\s+)?delivered\s+(?:primarily|mainly|predominantly|entirely|wholly|fully|100%)\s+"
    r"(?:online|(?:through|via|by)\s+distance\s+learning)"
    r"|primarily\s+(?:through|via|by)\s+distance\s+learning"
    r"|flexible\s+online\s+(?:program(?:me)?|course|degree|masters?)"
    r"|online\s+distance\s+learning\s+(?:program(?:me)?|course|degree)"
    r"|(?:100%|fully|entirely|wholly)\s+online\s+(?:program(?:me)?|course|degree|delivery|study)"
    r")\b",
    re.IGNORECASE,
)

# Explicit full-time on-campus / in-person attendance expectations.
# Checked BEFORE Blended heuristics so campus degrees that explicitly expect
# full-time students to attend on campus / in person are never downgraded to
# Blended because of part-time or VLE mentions elsewhere on the page.
_ON_CAMPUS_EXPLICIT_EXPECTATION_RE = re.compile(
    r"\b(?:"
    r"expect\s+full[\s\-]?time\s+students?\s+to\s+be\s+on[\s\-]?campus"
    r"|attend\s+(?:induction|teaching|lectures|seminars|events|supervision)[^.\n]{0,60}\bin[\s\-]?person"
    r"|supervision\s+in[\s\-]?person"
    r"|supervise\s+you\s+on[\s\-]?campus"
    r")\b",
    re.IGNORECASE,
)

# Teaching-method / VLE context where "blended" or "online lectures/sessions"
# describes classroom pedagogy on an on-campus course rather than Blended delivery.
_TEACHING_BLENDED_CONTEXT_RE = re.compile(
    r"\b(?:some\s+sessions\s+may\s+be\s+delivered\s+as\s+blended|"
    r"blended\s+learning\s+via\s+platforms?|blended\s+delivery\s+of\s+these\s+semesters|"
    r"intensive\s+preparation\s+and\s+blended\s+delivery|"
    r"(?:lectures|seminars|workshops|practical\s+activities)\s*,\s*blended\s+learning)\b",
    re.IGNORECASE,
)

_MODE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            # PR-1.5 prod regression: bare `\bblended\b` matched marketing
            # copy ("blended learning environment", "blended teaching
            # approach") on every VIT page and forced study_mode='Blended'
            # for all 24 staged courses. Require an explicit delivery
            # noun to follow the keyword (delivery / mode / format /
            # program / programme) so generic uses don't fire. Multi-mode
            # combos ("On Campus and Online") are still authoritative ONLY
            # when not modifying teaching nouns ("on-campus and online lectures").
            r"\b(blended|hybrid|mixed[\s\-]?mode)[\s\-]+"
            r"(delivery|mode|format|program(?:me)?)\b|"
            r"\bon[\s\-]?campus\s+(?:and|&)\s+online\b"
            r"(?!\s+(?:lectures?|sessions?|seminars?|tutorials?|workshops?|resources?|materials?|activities|support|classes|learning|teaching))|"
            r"\bonline\s+(?:and|&)\s+on[\s\-]?campus\b"
            r"(?!\s+(?:lectures?|sessions?|seminars?|tutorials?|workshops?|resources?|materials?|activities|support|classes|learning|teaching))",
            re.IGNORECASE,
        ),
        "Blended",
    ),
    (
        re.compile(
            r"\b(fully\s+online|100%\s+online|online\s+(?:study|delivery|course|mode)|distance\s+learning|distance\s+education)\b",
            re.IGNORECASE,
        ),
        "Online",
    ),
    (
        re.compile(
            r"\b(on[\s\-]?campus|in[\s\-]?person|face[\s\-]?to[\s\-]?face|onshore|"
            r"required\s+to\s+attend\s+(?:on\s+)?campus|attend\s+on\s+campus)\b",
            re.IGNORECASE,
        ),
        "On Campus",
    ),
    # Plain "Online" mention as a fallback — only matches when the more
    # specific patterns above didn't fire. Kept last so e.g. "online and
    # on-campus" is still classified as Blended.
    (re.compile(r"\bonline\b", re.IGNORECASE), "Online"),
)

# Detects "X% online" / "up to X% online" anywhere in the text — paired
# with an on-campus signal, this means Blended (a course that's mostly
# in-person but officially permits some online study).
_PERCENT_ONLINE_RE = re.compile(
    r"\b(?:up\s+to\s+)?\d{1,3}\s*%\s+online\b", re.IGNORECASE
)
_ON_CAMPUS_RE = re.compile(
    r"\b(?:on[\s\-]?campus|onshore|attend\s+on\s+campus|in[\s\-]?person|face[\s\-]?to[\s\-]?face)\b",
    re.IGNORECASE,
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
# B20: course pages frequently embed an enquiry-form `<select>` whose
# options literally read "Online Studies / On Campus / Blended". After
# tag-stripping that becomes a single line of prose with the word
# "Blended" in it, which the keyword fallback then claims as the
# course's mode. Same problem for `<form>` (other study-mode dropdowns)
# and `<nav>` / `<footer>` (site-wide navigation that lists every
# delivery option). Strip those *blocks entirely* — including their
# inner text — before we hand the HTML to the tag stripper.
_NOISE_BLOCK_RE = re.compile(
    r"<(select|form|nav|footer|aside)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
# Test providers use ``(Online)`` to describe the exam format, not the
# university course's delivery mode.  Keep the test name/score visible to the
# English extractor while removing only the misleading delivery token before
# the whole-page study-mode fallback runs.
_ONLINE_TEST_FORMAT_RE = re.compile(
    r"\b(TOEFL\s+Essentials)\s*\(\s*Online\s*\)",
    re.IGNORECASE,
)


def _utas_international_location_mode(html: str) -> tuple[str | None, str | None]:
    """Read delivery mode from UTAS's authoritative international Location card.

    UTAS keeps Domestic and International overview panels in the same HTML.
    Whole-page keyword matching can therefore select an on-campus value from
    the domestic panel even when the International panel says ``Online``.
    """
    soup = BeautifulSoup(html or "", "html.parser")
    panel = (
        soup.find(id="tabInternational")
        or soup.find(id="tabintl")
        or soup.find(attrs={"id": re.compile(r"tab.?international", re.I)})
    )
    if panel is None:
        return None, None

    location_column = None
    for heading in panel.find_all(re.compile(r"^h[1-6]$")):
        if heading.get_text(" ", strip=True).casefold() != "location":
            continue
        location_column = heading.find_parent("div", class_="course__icon-column")
        if location_column is not None:
            break
    if location_column is None:
        return None, None

    values = [
        node.get_text(" ", strip=True)
        for node in location_column.select(".course__location__heading")
        if node.get_text(" ", strip=True)
    ]
    if not values:
        return None, None

    classified = [
        (
            value,
            bool(re.fullmatch(r"(?:online|distance|external|virtual)", value, re.I)),
        )
        for value in values
    ]
    online_values = [value for value, is_online in classified if is_online]
    physical_values = [value for value, is_online in classified if not is_online]
    snippet = f"International Location: {', '.join(values)}"
    if online_values and physical_values:
        return "Blended", snippet
    if online_values:
        return "Online", snippet
    if physical_values:
        return "On Campus", snippet
    return None, None


def has_authoritative_online_location_evidence(
    study_mode_value: object,
    evidence: list[dict],
) -> bool:
    """Return True for a scoped/structured course delivery value of Online.

    These methods read a course-owned label or machine-readable attribute.  A
    synthetic university location must not turn their Online value into an
    on-campus offering.
    """
    if str(study_mode_value or "").strip().casefold() != "online":
        return False
    for item in evidence:
        if item.get("field_key") != "study_mode":
            continue
        normalized = item.get("normalized")
        normalized_value = (
            normalized.get("study_mode") if isinstance(normalized, dict) else normalized
        )
        value = normalized_value or item.get("value")
        if str(value or "").strip().casefold() != "online":
            continue
        if item.get("method") in {
            "study_mode:utas_international_location",
            "study_mode:span_id_delivery",
            "study_mode:data_attribute",
            "study_mode:strong_label",
            "study_mode:label",
            "study_mode:title_keyword",
            "study_mode:apu_course_authority",
            "study_mode:course_header_fact",
        }:
            return True
    return False

# Authoritative label-style declarations. Almost every reputable course
# page surfaces the delivery mode as a key/value pair in the course
# summary card or on the dedicated info page — `Mode of study:`,
# `Study mode:`, `Delivery mode:`, `Mode of attendance:` etc. When a page
# emits one of these explicit labels we trust the value next to the
# label and skip the broad keyword scan entirely.
#
# This is the bug that caused 7 of 9 ASA prod rows to stage as `Online`:
# ASA's marketing copy mentions "online courses" / "online study options"
# in nav and footer text. The old fallback (Pattern 2 then bare-`online`
# Pattern 4) matched those phrases first and returned "Online" before
# checking the actual `Mode of study: On Campus` cell on the course page.
#
# Capture is *token-restricted*: we explicitly list the words that can
# appear inside a mode value (on/campus/online/blended/hybrid/and/&/...)
# and stop capturing as soon as we hit anything else. This matters
# because tag-stripping flattens `<dd>On Campus</dd><p>Study online...`
# into `On Campus Study online...` — without the token cap the value
# capture greedily grabs the next paragraph and triggers Blended via
# "online and on campus" appearing in unrelated marketing copy.
_MODE_TOKEN = (
    r"on[\s\-]?campus|online|blended|hybrid|mixed[\s\-]?mode|flexible|"
    r"conventional|open\s+distance\s+learning|odl|"
    r"distance(?:\s+(?:learning|education))?|in[\s\-]?person|"
    r"face[\s\-]?to[\s\-]?face|onshore|remote"
)
# Colon-free "Study modes Online" / "Study mode: Blended" pattern used by
# ACAP and similar sites that render the mode as an adjacent text pair
# without a delimiter colon.  Checked BEFORE the percent-online heuristic
# so an explicit "Study modes Online" label wins over the noisy
# "100% online + on-campus" combination that incorrectly returns "Blended".
_MODE_JOINER = r"(?:\s+(?:and|or|&|/|,)\s+|\s*[/,]\s*)"
# Colon-free label: captures the full comma/slash-joined mode list so that
# "Study mode Online, On campus, Blended" returns "Online, On campus, Blended"
# (→ Blended via _classify_label_value) rather than just "Online".
_STUDY_MODES_NOCOLON_RE = re.compile(
    r"\bstudy\s+modes?\s+"
    r"((?:" + _MODE_TOKEN + r")(?:" + _MODE_JOINER + r"(?:" + _MODE_TOKEN + r"))*)\b",
    re.IGNORECASE,
)
# Delimiter is REQUIRED (`:`, `-`, `–`). Without it the regex fires on
# unlabelled prose like "learn about mode of study online" and treats
# that as authoritative — code review caught this exact false positive.
# When a page uses a `<dt>Mode of study</dt><dd>On Campus</dd>` layout
# (no colon in the source) the existing bare-keyword pattern set still
# classifies "On Campus" correctly via the fallback path, so we don't
# lose coverage by requiring the delimiter here.
_LABEL_RE = re.compile(
    rf"\b(?:mode\s+of\s+(?:study|attendance|delivery|learning)|study\s+mode|"
    rf"delivery\s+mode|attendance\s+mode|study\s+method|"
    rf"learning\s+(?:mode|method)|delivery\s+method)\b\s*[:\-–]\s*"
    rf"((?:{_MODE_TOKEN})(?:{_MODE_JOINER}(?:{_MODE_TOKEN}))*)",
    re.IGNORECASE,
)

# Map a label *value* to a canonical study-mode label. Order matters —
# Blended must match before On Campus / Online so a value like
# "On Campus and Online" goes to Blended (the multi-mode case) rather
# than the first-keyword winner.
_VALUE_TO_LABEL: tuple[tuple[re.Pattern[str], str], ...] = (
    # Blended first — catches multi-mode combos and all Blended keywords.
    # "Flexible" is an AU-specific term that means students can switch
    # between on-campus and online — semantically identical to Blended.
    (re.compile(r"blended|hybrid|mixed|flexible", re.I), "Blended"),
    (re.compile(r"on[\s\-]?campus\s*(?:and|or|&|/|,)\s*online|online\s*(?:and|or|&|/|,)\s*on[\s\-]?campus", re.I), "Blended"),
    # Raffles and similar providers label their campus route "Conventional"
    # and remote route "Open Distance Learning". An explicit combined value
    # means the programme offers both routes, not that it is online-only.
    (re.compile(r"conventional\s*(?:and|or|&|/|,)\s*(?:open\s+distance\s+learning|odl)|(?:open\s+distance\s+learning|odl)\s*(?:and|or|&|/|,)\s*conventional", re.I), "Blended"),
    (re.compile(r"on[\s\-]?campus|in[\s\-]?person|face[\s\-]?to[\s\-]?face|onshore|conventional", re.I), "On Campus"),
    # Distance → Online per user spec: "distance learning" is fully remote.
    (re.compile(r"online|distance|remote|\bodl\b", re.I), "Online"),
)


def _strip_tags(html: str) -> str:
    cleaned = _NOISE_BLOCK_RE.sub(" ", html or "")
    return _WS_RE.sub(" ", _TAG_RE.sub(" ", cleaned))


# "Recently viewed" sidebar strips — same contamination vector as the
# intake extractor: UniSQ (and similar sites) embed other courses' campus
# names ("Toowoomba", "Springfield") and mode text ("On Campus") in a
# "Recently viewed" widget.  When the keyword-fallback pattern scan runs on
# the full tag-stripped text it finds "On Campus" from the sidebar instead
# of the current course's own Location field, misclassifying online-only
# courses as "On Campus".  Strip this block before the fallback keyword scan
# (the structural pre-passes — span-id, data-attribute, strong-label —
# operate on the raw HTML and are unaffected).
_RECENTLY_VIEWED_SM_RE = re.compile(
    r"recently\s+viewed\b.{0,3000}",
    re.IGNORECASE | re.DOTALL,
)


# UOW (and Webflow-based sites) publish delivery mode as
# ``<span id="delivery">On Campus</span>`` in their static HTML.
# This is the most reliable signal on those pages because it is a
# machine-readable data attribute — not prose that might contain the
# word "online" in unrelated marketing copy.
#
# Pattern also covers id="study-mode" and id="mode" for other
# universities that follow the same id-keyed idiom.
_SPAN_ID_DELIVERY_RE = re.compile(
    r'<span[^>]+\bid=["\'](?:delivery|study[-_]?mode|mode)["\'][^>]*>([^<]{1,120})</span>',
    re.IGNORECASE,
)

# ── data-attribute patterns (Step 0b) ─────────────────────────────────────
# Some universities (e.g. newer React/Vue SPAs) encode study mode directly in
# HTML data-attributes such as data-delivery="On Campus", data-mode="Online",
# data-study-mode="Blended".  These are highly reliable — zero prose noise.
# Covers both quoted attribute forms and the most common attribute names.
_DATA_ATTR_MODE_RE = re.compile(
    r'data-(?:delivery|mode|study[-_]?mode|attendance[-_]?mode|'
    r'learning[-_]?mode|delivery[-_]?mode)\s*=\s*["\']([^"\']{1,80})["\']',
    re.IGNORECASE,
)


def _extract_data_attribute_mode(html: str) -> tuple[str | None, str | None]:
    """Return ``(canonical_mode, snippet)`` when the page contains an HTML
    element with a ``data-delivery`` / ``data-mode`` / ``data-study-mode``
    attribute whose value maps to a recognised canonical mode.

    This targets modern SPA sites that embed structured delivery data in the
    HTML source even though the visible text is rendered by JavaScript.
    """
    if not html:
        return None, None
    for m in _DATA_ATTR_MODE_RE.finditer(html):
        value = m.group(1).strip()
        canonical = _classify_label_value(value)
        if canonical:
            snippet = html[max(0, m.start() - 10) : m.end() + 10].strip()
            return canonical, snippet
    return None, None


def _extract_span_id_delivery(html: str) -> tuple[str | None, str | None]:
    """Return ``(canonical_mode, snippet)`` when the page contains a
    ``<span id="delivery">VALUE</span>`` (or id="study-mode" / id="mode").

    This targets UOW's static HTML structure, which puts the delivery
    mode into a named ``<span>`` element rather than a ``<dt>`` or
    ``<strong>`` label.  The regex is applied directly to the raw HTML
    so it works even on pages where the surrounding context would
    confuse a tag-stripped pass.
    """
    if not html:
        return None, None
    m = _SPAN_ID_DELIVERY_RE.search(html)
    if not m:
        return None, None
    value = m.group(1).strip().lstrip(":-– ")
    canonical = _classify_label_value(value)
    if canonical:
        return canonical, f'<span id="delivery">{value}</span>'
    return None, None


def extract_apu_course_mode(html: str, url: str) -> tuple[str | None, str | None]:
    """Extract APU's delivery mode from the current course identity only.

    APU puts links to its ODL catalogue and online-learning navigation on
    otherwise ordinary course pages.  Consequently a page-wide keyword scan
    is not a useful signal for this host.  The course title, H1, and URL are
    the only authoritative fields here; a standard ``/course/`` page is an
    on-campus course unless that identity explicitly says ODL.

    This intentionally remains narrowly scoped to APU course URLs so it
    cannot change mode extraction for other sites or for APU catalogue pages.
    """
    if not html or not url:
        return None, None
    parsed = urllib.parse.urlparse(url)
    if parsed.netloc.lower() not in {"apu.edu.my", "www.apu.edu.my"} or not re.match(
        r"^/course(?:/|$)", parsed.path or "", re.IGNORECASE
    ):
        return None, None

    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    headings = " ".join(
        node.get_text(" ", strip=True) for node in soup.find_all("h1")
    )
    is_odl = bool(re.search(r"\bODL\b", f"{title} {headings}", re.IGNORECASE))
    is_odl = is_odl or bool(
        re.search(r"(?:^|[-_/])odl(?:$|[-_/])", parsed.path, re.IGNORECASE)
    )
    mode = "Online" if is_odl else "On Campus"
    snippet = (
        f"APU course authority: title={title!r}; h1={headings!r}; "
        f"url_path={parsed.path!r}"
    )
    return mode, snippet


# PR-6 Bug 2: ASA / VIT publish delivery as `<strong>Delivery</strong>`
# (or `<strong>Delivery:</strong>`, etc.) and put the value in either
# the next sibling element (ASA: <div><strong>Delivery</strong></div>
# <div>Face to Face on campus</div>) or inline after the strong tag
# (VIT: <p><strong>Delivery:</strong> ...</p>). Tag-stripping flattens
# both into a single token run; in ASA's case the previous Location
# value ("Sydney, Online") collides with the next "Delivery" label and
# the keyword regex fires on the substring "Online Delivery", returning
# "Online" for an on-campus course.
#
# This whitelist is the set of label *words* that, when wrapped by a
# `<strong>` (or `<b>`) tag, mean "the next text you see is the
# delivery mode value". Bare `mode` is intentionally excluded — too
# many false-positive contexts (Test Mode, Edit Mode, …).
_STRONG_LABEL_RE = re.compile(
    r"(?:delivery|study\s+mode|study\s+method|delivery\s+mode|"
    r"delivery\s+method|attendance\s+mode|learning\s+mode|"
    r"learning\s+method|mode\s+of\s+(?:study|attendance|delivery|learning))",
    re.IGNORECASE,
)

# Walk forward from the strong tag at most this many chars of value
# text. 300 is wide enough for "On Campus and Online" / "Face to Face
# on campus" / "Blended (mostly online)" while keeping the walk from
# accumulating unrelated paragraphs on pages that lack a next strong
# / heading boundary.
_STRONG_VALUE_CHAR_CAP = 300


def _classify_label_value(value: str) -> str | None:
    """Map the raw text after a `Mode of study:` label to a canonical
    label, or ``None`` when the value is gibberish (e.g. label was found
    but followed by an unrelated word in noisy HTML).
    """
    for pattern, label in _VALUE_TO_LABEL:
        if pattern.search(value):
            return label
    return None


def _extract_strong_label_value(html: str) -> tuple[str | None, str | None]:
    """Structural pre-pass for label/value idioms in the DOM. Returns
    ``(canonical_study_mode, snippet)`` or ``(None, None)``.

    Recognised idioms (all read the value from the DOM rather than from a
    flattened tag-stripped token run):

    * ``<strong>Delivery</strong>`` / ``<b>Delivery:</b>`` — value either
      inline after the bold tag (VIT) or in the next sibling element
      (ASA's adjacent-div layout). Walks forward in document order until
      the next labelled boundary.
    * ``<dt>Mode of study</dt><dd>On Campus</dd>`` — definition lists,
      with or without a colon in the label. Reads the value from the
      matching ``<dd>`` sibling.
    * ``<th>Delivery</th><td>Face to Face</td>`` — table key/value rows.
      Reads the value from the matching ``<td>`` sibling.

    Why this exists: the original tag-stripped fallback flattened
    ASA's `<div><strong>Location</strong></div><div>Sydney, Online
    </div><div><strong>Delivery</strong></div><div>Face to Face on
    campus</div>` into a single token run that contained the substring
    ``Online Delivery`` at the boundary between the Location value
    and the next label. ``_MODE_PATTERNS[1]`` then matched
    ``online\\s+delivery`` and returned "Online" — the wrong answer
    for an on-campus course. The same boundary-collision bug class
    applies to any flattened label/value layout (definition lists,
    table rows, list items), so the structural pre-pass covers all of
    them by reading the value cell directly out of the DOM.
    """
    if not html:
        return None, None
    try:
        from bs4 import BeautifulSoup
        from bs4.element import NavigableString, Tag
    except ImportError:  # pragma: no cover - bs4 is a hard dep
        return None, None

    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:  # pragma: no cover - defensive
        return None, None

    # `<dt>` / `<th>` are added so definition-list and table-row
    # idioms get the same DOM-aware treatment as the original
    # `<strong>` / `<b>` cases. For dt/th the value lives in the
    # paired `<dd>` / `<td>` sibling, so we read it directly via
    # `find_next_sibling` rather than walking forward across
    # arbitrary descendants — that way unrelated paragraphs after
    # the `<dd>` (e.g. marketing copy) can't pollute the value.
    for label_tag in soup.find_all(("strong", "b", "dt", "th")):
        label_raw = label_tag.get_text(" ", strip=True).rstrip(":").strip()
        if not label_raw or not _STRONG_LABEL_RE.fullmatch(label_raw):
            continue

        value_text: str | None = None
        if label_tag.name == "dt":
            sibling = label_tag.find_next_sibling("dd")
            if sibling is not None:
                value_text = sibling.get_text(" ", strip=True)
        elif label_tag.name == "th":
            sibling = label_tag.find_next_sibling("td")
            if sibling is not None:
                value_text = sibling.get_text(" ", strip=True)
        else:
            parts: list[str] = []
            char_count = 0
            for node in label_tag.next_elements:
                if isinstance(node, Tag):
                    # Stop at the next labelled value or a major
                    # section break — beyond these the text belongs
                    # to a different field entirely. `dt`/`th`/`tr`
                    # are included so a `<strong>` sitting inside a
                    # definition list or table row doesn't bleed
                    # into the next pair / row.
                    if node is label_tag:
                        continue
                    if node.name in ("strong", "b", "h1", "h2", "h3",
                                     "h4", "h5", "h6", "dt", "th",
                                     "tr"):
                        break
                    continue
                if isinstance(node, NavigableString):
                    text = str(node).strip()
                    if not text:
                        continue
                    parts.append(text)
                    char_count += len(text) + 1
                    if char_count >= _STRONG_VALUE_CHAR_CAP:
                        break
            value_text = " ".join(parts)

        if not value_text:
            continue
        # Strip leading delimiters carried in from a colon outside
        # the label tag (e.g. `<strong>Delivery</strong>: Face to
        # face`).
        value_text = value_text.lstrip(":-– ").strip()
        if not value_text:
            continue
        canonical = _classify_label_value(value_text)
        if canonical:
            snippet = (
                f"<{label_tag.name}>{label_raw}</{label_tag.name}> -> "
                f"{value_text[:80]}"
            )
            return canonical, snippet
    return None, None


def classify_study_mode(
    page_text: str,
) -> tuple[str | None, str | None, float | None]:
    """Return ``(study_mode, snippet, confidence)``.

    Order of operations:

    0. **id="delivery" span** — UOW and similar sites embed the mode as a
       machine-readable ``<span id="delivery">On Campus</span>`` in static
       HTML.  This is the highest-confidence signal because it is a data
       attribute, not prose.  Checked first so it wins over all text-based
       patterns.
    1. **Strong-label DOM pre-pass** — ``<strong>Delivery</strong>`` /
       ``<dt>Mode of study</dt>`` / ``<th>Delivery</th>`` structural idioms
       read the value directly from the DOM, immune to tag-stripping
       boundary collisions (ASA's "Online Delivery" false-positive).
    2. **Label-regex pass** — ``Mode of study: On Campus`` in tag-stripped
       plain text.
    3. **Percent-online + on-campus** — classify as Blended when the page
       reports both a campus and a percentage-online figure.
    4. **Keyword fallback** — Blended → Online → On Campus → bare "online".

    The third return is the confidence the extractor should attach to
    the result. Authoritative paths (id-span, label, percent-online +
    on-campus, explicit multi-keyword pattern) return 0.7–0.9. The
    bare-``\\bonline\\b`` fallback returns 0.5 because it routinely fires
    on footer / marketing copy.  Returns ``(None, None, None)`` when no
    pattern matches.
    """
    # ── Step 0a: id="delivery" span (UOW / Webflow) ───────────────────────
    # Highest confidence: the value is in a named element, not prose.
    span_label, span_snippet = _extract_span_id_delivery(page_text)
    if span_label:
        return span_label, span_snippet, 0.9

    # ── Step 0b: data-attribute patterns (SPA / React / Vue sites) ────────
    # data-delivery="On Campus", data-mode="Online", data-study-mode="Blended"
    # are machine-readable attributes — confidence as high as the span-id path.
    data_attr_label, data_attr_snippet = _extract_data_attribute_mode(page_text)
    if data_attr_label:
        return data_attr_label, data_attr_snippet, 0.9

    # PR-6 Bug 2 — structural pre-pass SECOND. The DOM-aware
    # `<strong>Delivery</strong>` / sibling-div detector reads value
    # text out of the DOM directly, so it can't be fooled by
    # tag-stripping boundary collisions like ASA's
    # `Sydney, Online` + `Delivery` → flattened `Online Delivery`
    # → wrong "Online" classification. Returns immediately when it
    # finds a value the canonical-label classifier recognises.
    strong_label, strong_snippet = _extract_strong_label_value(page_text)
    if strong_label:
        return strong_label, strong_snippet, 0.7

    plain = _strip_tags(page_text)
    plain = _ONLINE_TEST_FORMAT_RE.sub(r"\1", plain)

    # Strip "Recently viewed" sidebar and accommodation/testimonial marketing blurbs
    # from the keyword-fallback text so unrelated housing copy ("We have rooms on
    # campus to suit every budget") or student quotes never become study_mode evidence.
    plain = _RECENTLY_VIEWED_SM_RE.sub("", plain)
    plain = re.sub(
        r"[^.\n]{0,120}\b(?:rooms?\s+on\s+campus|accommodation\s+guarantee|"
        r"halls?\s+of\s+residence|living\s+on\s+campus|student\s+accommodation|"
        r"suit\s+every\s+budget)\b[^.\n]{0,120}",
        " ",
        plain,
        flags=re.I,
    )

    label_match = _LABEL_RE.search(plain)
    nocolon_m = _STUDY_MODES_NOCOLON_RE.search(plain)

    # Step 2: use whichever label-style match appears EARLIEST in the text.
    #
    # Why position-first: course summary panels are always at the page top;
    # per-unit/subject descriptions with their own "Delivery Mode: On Campus,
    # Online" entries appear later.  If the colon-delimited label (_LABEL_RE)
    # comes from a subject description AFTER the course-level panel
    # (_STUDY_MODES_NOCOLON_RE matches "Study mode Online"), preferring the
    # earlier nocolon match returns the correct course-level mode.
    #
    # The nocolon match still runs BEFORE the percent-online heuristic per the
    # original Step 2b requirement — that invariant is preserved here because
    # the percent-online check is further below regardless of which label wins.
    _use_nocolon = nocolon_m and (
        not label_match or nocolon_m.start() < label_match.start()
    )
    if _use_nocolon and nocolon_m:
        canonical = _classify_label_value(nocolon_m.group(1))
        if canonical:
            start = max(0, nocolon_m.start() - 10)
            end = min(len(plain), nocolon_m.end() + 10)
            return canonical, plain[start:end].strip(), 0.7

    if label_match:
        value = label_match.group(1).strip()
        canonical = _classify_label_value(value)
        if canonical:
            start = max(0, label_match.start() - 20)
            end = min(len(plain), label_match.end() + 20)
            return canonical, plain[start:end].strip(), 0.7

    prim_online = _PRIMARY_ONLINE_DISTANCE_RE.search(plain)
    if prim_online:
        start = max(0, prim_online.start() - 60)
        end = min(len(plain), prim_online.end() + 80)
        return "Online", plain[start:end].strip(), 0.95

    explicit_campus = _ON_CAMPUS_EXPLICIT_EXPECTATION_RE.search(plain)
    if explicit_campus:
        start = max(0, explicit_campus.start() - 40)
        end = min(len(plain), explicit_campus.end() + 80)
        return "On Campus", plain[start:end].strip(), 0.9

    pct = _PERCENT_ONLINE_RE.search(plain)
    if pct and _ON_CAMPUS_RE.search(plain):
        start = max(0, pct.start() - 60)
        return "Blended", plain[start : pct.end() + 60].strip(), 0.7

    last_idx = len(_MODE_PATTERNS) - 1
    for i, (pattern, label) in enumerate(_MODE_PATTERNS):
        m = pattern.search(plain)
        if m:
            if label == "Blended":
                ctx_win = plain[max(0, m.start() - 80) : min(len(plain), m.end() + 80)]
                if _TEACHING_BLENDED_CONTEXT_RE.search(ctx_win):
                    continue
            start = max(0, m.start() - 30)
            # PR-5 Bug 2: bare-`\bonline\b` is the last pattern and is
            # the noisy one — drop confidence so location/PDF signals
            # outrank it during downstream merges.
            confidence = 0.5 if i == last_idx else 0.7
            return label, plain[start : m.end() + 30].strip(), confidence
    return None, None, None


def derive_mode_from_location(location_str: str | None) -> str | None:
    """Derive a study-mode signal purely from the course_location field.

    Called by the pipeline *after* all extractors have run as a fallback /
    correction step.  The location extractor strips virtual/online keywords
    from its output, so a non-empty ``course_location`` value means the
    course has at least one physical campus.

    Returns:
        ``"On Campus"`` — location is non-empty (physical campus confirmed).
        ``None``        — location is absent or blank; no derivation possible.
    """
    if not location_str:
        return None
    stripped = location_str.strip().strip("/").strip()
    if stripped:
        return "On Campus"
    return None


# Per-host suppression list: universities whose pages contain structural
# "online" labels (e.g. "Apply online", "Online resources") that trigger
# the label-regex or strong-label pass at 0.70 confidence and then block
# Gemini PRIMARY from overwriting with the correct "On Campus" value (the
# structural protection in single_course.py prevents Gemini from overriding
# any study_mode: prefix method).
#
# For these hosts the rule extractor returns an empty list so Gemini can
# write study_mode freely. Genuinely online courses at these universities
# are still detected by Gemini (which reads the full page context).
#
# UEL (2026-05-31): every course page contains "apply online" / "online
# student services" text that triggers the label pass → 'Online' at 0.70,
# blocking Gemini's correct 'On Campus' extraction.
_STUDY_MODE_RULE_SUPPRESSED_HOSTS: frozenset[str] = frozenset({
    # Canterbury (UC): "UC Online Staff" appears in the site-wide nav on
    # EVERY page inside a non-<nav> element, so _NOISE_BLOCK_RE cannot strip
    # it.  The bare \bonline\b fallback (confidence 0.5) fires on that nav
    # text and the structural protection in single_course.py then blocks
    # Gemini from overriding it.  Suppress the rule pass so Gemini reads the
    # actual course content and classifies correctly.
    "www.canterbury.ac.nz",
    "canterbury.ac.nz",
    # Add new hosts via YAML (extraction.study_mode.suppress_nav_rule: true)
    # rather than extending this list.  UEL and WLV were migrated to YAML.
})


def port_course_instance_modes(html: str, url: str) -> list[str] | None:
    """Portsmouth publishes delivery for this exact course in JSON-LD.

    Page-wide prose includes English-language *distance learning exclusions*
    and navigation to unrelated online courses; neither describes this award.
    """
    soup = BeautifulSoup(html, "html.parser")
    target = url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            document = json.loads(script.get_text() or "")
        except (ValueError, TypeError):
            continue
        nodes = document.get("@graph", []) if isinstance(document, dict) else []
        if isinstance(document, dict) and document.get("@type") == "Course":
            nodes = [document, *nodes]
        for node in nodes:
            if not isinstance(node, dict) or node.get("@type") != "Course":
                continue
            if str(node.get("url") or "").rstrip("/") != target:
                continue
            instances = node.get("hasCourseInstance") or []
            if isinstance(instances, dict):
                instances = [instances]
            modes = []
            for instance in instances:
                if not isinstance(instance, dict):
                    continue
                value = instance.get("courseMode") or []
                modes.extend(value if isinstance(value, list) else [value])
            if modes:
                return [str(m) for m in modes]
    return None


def _port_course_instance_mode(html: str, url: str) -> tuple[str, str] | None:
    modes = port_course_instance_modes(html, url)
    if not modes:
        return None
    labels = " ".join(modes).lower()
    campus = "on campus" in labels or "on-campus" in labels
    online = "online" in labels or "distance learning" in labels
    if campus or online:
        mode = "Blended" if campus and online else "On Campus" if campus else "Online"
        return mode, f"CourseInstance courseMode: {', '.join(modes)}"
    return None


async def extract(html: str, url: str) -> list[ExtractionResult]:
    from .aru_course_delivery import course_delivery
    handled, owned_mode, owned_snippet = course_delivery(html, url)
    if handled:
        return [
            ExtractionResult(
                field_key=field_key, value=owned_mode,
                normalized={"study_mode": owned_mode}, confidence=0.98,
                method="study_mode:course_header_fact", snippet=owned_snippet,
            )
        ] if owned_mode else []
    import urllib.parse as _up
    _host = _up.urlparse(url).netloc.lower()
    if _host in {"www.plymouth.ac.uk", "plymouth.ac.uk"}:
        # Plymouth repeats an Academic Partnerships blurb on campus course
        # pages: "enrol ... closer to home, or engage in distance learning".
        # That is about the university's partnerships, not this award's
        # delivery. Remove only the containing blurb, not genuine labelled
        # online delivery elsewhere on the page.
        _soup = BeautifulSoup(html, "html.parser")
        for _panel in _soup.select(".module-accordion-body"):
            # The words are split by an <a> on the live page, so no single
            # text node contains the full sentence. Drop the smallest
            # containing div; leave the rest of the course panel untouched.
            for _div in reversed(_panel.select("div")):
                _copy = " ".join(" ".join(_div.stripped_strings).casefold().split())
                if (
                    "our academic partnerships enable students" in _copy
                    and "engage in distance learning" in _copy
                ):
                    _div.decompose()
                    break
        html = str(_soup)
    if _host in {"www.port.ac.uk", "port.ac.uk"}:
        _port_mode = _port_course_instance_mode(html, url)
        if _port_mode:
            _mode, _snippet = _port_mode
            return [
                ExtractionResult(
                    field_key=field_key,
                    value=_mode,
                    normalized={"study_mode": _mode},
                    confidence=0.95,
                    method="study_mode:port_course_instance",
                    snippet=_snippet,
                )
            ]
    if _host == "winchester.ac.uk" or _host.endswith(".winchester.ac.uk"):
        # Winchester's labelled Location fact frequently contains delivery
        # prose.  Classify that bounded course-owned value before page-wide
        # keyword rules can turn "Blended ... on campus" into On Campus.
        _soup = BeautifulSoup(html, "html.parser")
        for _fact in _soup.select(".uow-course-content__overview-info"):
            _heading = _fact.find(["h2", "h3", "h4", "dt"])
            if (
                not _heading
                or _heading.get_text(" ", strip=True).casefold() != "location"
            ):
                continue
            _value_node = _fact.find(["p", "dd", "ul", "ol"])
            _value = (
                _value_node.get_text(" ", strip=True) if _value_node else ""
            )
            _mode = (
                "Blended"
                if "blend" in _value.casefold()
                else "On Campus"
                if re.search(r"\bon[\s-]+campus\b", _value, re.I)
                else None
            )
            if _mode:
                return [
                    ExtractionResult(
                        field_key=field_key,
                        value=_mode,
                        normalized={"study_mode": _mode},
                        confidence=0.99,
                        method="study_mode:winchester_course_fact",
                        snippet=_value[:200],
                    )
                ]
            break
    # APU course identity is authoritative.  Do this before all generic
    # label/keyword passes: its page-wide navigation and related-course
    # catalogue contain many unrelated "Online" / "ODL" mentions.
    _apu_mode, _apu_snippet = extract_apu_course_mode(html, url)
    if _apu_mode:
        return [
            ExtractionResult(
                field_key=field_key,
                value=_apu_mode,
                normalized={"study_mode": _apu_mode},
                confidence=1.0,
                method="study_mode:apu_course_authority",
                snippet=_apu_snippet,
            )
        ]
    if _host == "utas.edu.au" or _host.endswith(".utas.edu.au"):
        _utas_mode, _utas_snippet = _utas_international_location_mode(html)
        if _utas_mode:
            return [
                ExtractionResult(
                    field_key=field_key,
                    value=_utas_mode,
                    normalized={"study_mode": _utas_mode},
                    confidence=0.95,
                    method="study_mode:utas_international_location",
                    snippet=_utas_snippet,
                )
            ]
    from app.services.scraper.extractors.course_header_delivery import course_header_delivery

    header_fact = course_header_delivery(html)
    if header_fact is not None:
        mode, quote = header_fact
        if mode is None:
            return []  # Conflicting owned facts must not fall back to keyword guesses.
        return [ExtractionResult(
            field_key=field_key, value=mode, normalized={"study_mode": mode},
            confidence=0.99, method="study_mode:course_header_fact", snippet=quote,
        )]
    # Suppress rule-based study-mode classification when:
    # 1. Per-uni YAML extraction.study_mode.suppress_nav_rule: true (preferred)
    # 2. Host is in the hardcoded _STUDY_MODE_RULE_SUPPRESSED_HOSTS list
    _suppress_rule = _host in _STUDY_MODE_RULE_SUPPRESSED_HOSTS
    if not _suppress_rule:
        try:
            from app.services.scraper.config.context import get_uni_config as _get_sm_cfg
            _sm_uni = _get_sm_cfg()
            if _sm_uni is not None:
                _sm_opts = getattr(_sm_uni.extraction, "study_mode", None)
                if _sm_opts is not None and getattr(_sm_opts, "suppress_nav_rule", False):
                    _suppress_rule = True
        except Exception:
            pass
    if _suppress_rule:
        # LSBU's global utility copy looks like a delivery label in flattened
        # text. Preserve explicit course-owned labels while suppressing that
        # page-wide rule: genuinely online courses must still be rejected by
        # the global online-only staging guard.
        if _host in {"www.lsbu.ac.uk", "lsbu.ac.uk"}:
            _main = BeautifulSoup(html, "html.parser").find("main")
            if _main is not None:
                _mode, _snippet = _extract_strong_label_value(str(_main))
                if _mode:
                    return [
                        ExtractionResult(
                            field_key=field_key,
                            value=_mode,
                            confidence=0.9,
                            method="study_mode:strong_label",
                            snippet=_snippet or "",
                        )
                    ]
        return []

    # Preserve structural provenance instead of flattening every deterministic
    # result into ``study_mode:rule``. Downstream location correction is
    # intentionally allowed to replace noisy keyword-only Online matches, but
    # must never replace a course-owned labelled value (Monash: ``Study mode
    # Online``) with a synthetic/default campus.
    _structured_candidates = (
        ("study_mode:span_id_delivery", _extract_span_id_delivery(html), 0.9),
        ("study_mode:data_attribute", _extract_data_attribute_mode(html), 0.9),
        ("study_mode:strong_label", _extract_strong_label_value(html), 0.7),
    )
    for _method, (_mode, _snippet), _confidence in _structured_candidates:
        if _mode:
            return [
                ExtractionResult(
                    field_key=field_key,
                    value=_mode,
                    normalized={"study_mode": _mode},
                    confidence=_confidence,
                    method=_method,
                    snippet=_snippet,
                )
            ]

    _plain = _RECENTLY_VIEWED_SM_RE.sub("", _strip_tags(html))
    _label_match = _LABEL_RE.search(_plain)
    _nocolon_match = _STUDY_MODES_NOCOLON_RE.search(_plain)
    _chosen = None
    if _nocolon_match and (
        not _label_match or _nocolon_match.start() < _label_match.start()
    ):
        _chosen = _nocolon_match
    elif _label_match:
        _chosen = _label_match
    if _chosen:
        _label_mode = _classify_label_value(_chosen.group(1))
        if _label_mode:
            return [
                ExtractionResult(
                    field_key=field_key,
                    value=_label_mode,
                    normalized={"study_mode": _label_mode},
                    confidence=0.7,
                    method="study_mode:label",
                    snippet=_plain[
                        max(0, _chosen.start() - 20) : _chosen.end() + 20
                    ].strip(),
                )
            ]

    mode, snippet, confidence = classify_study_mode(html)
    if not mode:
        return []

    # ── YAML study_mode controls ─────────────────────────────────────────────
    # online_only_requires_strong_evidence: suppress bare \bonline\b fallback
    # (confidence 0.5) so stray nav / footer / utility copy does not mark a
    # campus course as Online.
    # prefer_location_over_online_keyword: if a location was already found on
    # the page, suppress the bare-keyword Online result at the extractor level.
    if mode == "Online" and (confidence is None or confidence < 0.7):
        try:
            from app.services.scraper.config.context import (
                get_uni_config as _get_sm_cfg,
            )
            _sm_uni = _get_sm_cfg()
            if _sm_uni is not None:
                _sm_opts = getattr(_sm_uni.extraction, "study_mode", None)
                if _sm_opts is not None:
                    if getattr(_sm_opts, "online_only_requires_strong_evidence", False):
                        import logging as _sm_log
                        _sm_log.getLogger(__name__).info(
                            "[STUDY_MODE] suppressed bare 'online' keyword result for %s"
                            " (online_only_requires_strong_evidence=True)", url
                        )
                        return []
        except Exception:
            pass

    return [
        ExtractionResult(
            field_key=field_key,
            value=mode,
            normalized={"study_mode": mode},
            confidence=confidence if confidence is not None else 0.7,
            method="study_mode:rule",
            snippet=snippet,
        )
    ]
