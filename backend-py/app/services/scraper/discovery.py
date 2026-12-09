"""Discover course pages from a university homepage.

Slimmed-down port of Node ``crawlForCourseLinks`` /
``isCourseUrl`` / ``isCourseText`` (artifacts/api-server/src/routes/scrape.ts
~6700-6850 + helpers). The full Node version walks the DOM with cheerio,
follows pagination, parses sitemaps, and probes JSON APIs. The Python
port covers the two highest-yield paths: HTML link harvesting + sitemap
fallback. AI-assisted discovery (Gemini classifier) is wired separately
in ``app/services/ai/gemini_client.py`` and not invoked from the
orchestrator yet.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse, urlunparse, urlencode, parse_qsl, parse_qs, unquote

from app.config import settings
from app.services.scraper.http_fetcher import fetch_html, format_fetch_error
from app.services.scraper.url_identity import canonical_course_url_key

log = logging.getLogger(__name__)

_PLYMOUTH_PG_SLUG = re.compile(
    r"^(?:msc|mres|resm|ma|mba|mphil|phd|pgcert|pgdip|pgce|llm|"
    r"edd|dclinpsy|mclinres|mclined|md|engd|dba|doctor|march)-",
    re.IGNORECASE,
)


async def _repair_plymouth_course_routes(
    found: dict[str, str],
) -> dict[str, str]:
    """Verify Plymouth's stale sitemap PG links before changing their identity.

    Its official course sitemap lists postgraduate MSc/PhD/etc. pages under
    /courses/undergraduate/, where they return 404. Never infer a new URL
    merely from an award prefix: a valid undergraduate route must stay put.
    """
    import httpx

    candidates = []
    for url in found:
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.netloc.lower() not in {
            "www.plymouth.ac.uk", "plymouth.ac.uk",
        } or parsed.query or parsed.fragment:
            continue
        prefix = "/courses/undergraduate/"
        if not parsed.path.startswith(prefix):
            continue
        slug = parsed.path[len(prefix):].strip("/")
        if "/" not in slug and _PLYMOUTH_PG_SLUG.match(slug):
            candidate = urlunparse(parsed._replace(
                path=parsed.path.replace(prefix, "/courses/postgraduate/", 1),
            ))
            candidates.append((url, candidate))

    if not candidates:
        return found

    sem = asyncio.Semaphore(12)
    async with httpx.AsyncClient(follow_redirects=True, timeout=5.0) as client:
        async def verify(original: str, replacement: str) -> tuple[str, str] | None:
            async with sem:
                try:
                    old = await client.head(original)
                    if old.status_code != 404:
                        return None
                    new = await client.head(replacement)
                    if new.status_code == 200 and (
                        str(new.url).rstrip("/") == replacement.rstrip("/")
                    ):
                        return original, replacement
                except (httpx.HTTPError, ValueError):
                    pass
                return None

        tasks = [
            asyncio.create_task(verify(original, replacement))
            for original, replacement in candidates
        ]
        done, pending = await asyncio.wait(tasks, timeout=35)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        rewrites = dict(
            result for task in done
            if not task.cancelled() and not task.exception()
            if (result := task.result()) is not None
        )

    if rewrites:
        log.info(
            "[DISCOVER] Plymouth: verified %d stale undergraduate sitemap "
            "URLs against live postgraduate pages", len(rewrites),
        )
    # Deduplicate when BFS or the sitemap also found the live PG route.
    repaired: dict[str, str] = {}
    for url, name in found.items():
        fixed = rewrites.get(url, url)
        repaired.setdefault(fixed, name)
    return repaired

_SEMANTIC_PAGINATION_QUERY_KEYS = frozenset(
    {
        "page",
        "p",
        "offset",
        "start",
        "pageindex",
        "pagenumber",
        "currentpage",
    }
)


_COURSE_URL_HINTS = (
    "/course/",
    "/courses/",
    "/course-structure/",
    "/international/courses/",
    "/program/",
    "/programs/",
    "/programme/",
    "/programmes/",
    "/study/",
    "/studies/",
    "/degree/",
    "/degrees/",
    "/major/",
    "/majors/",
    "/discipline/",
    # UK universities (e.g. Sunderland) use /postgraduate/<slug> and
    # /undergraduate/<slug> as their individual course page URLs rather than
    # nesting under /courses/ or /programme/.  Without these hints every
    # sitemap URL for those institutions is rejected by _is_course_loc()
    # and the sitemap fallback returns 0 candidates.
    "/postgraduate/",
    "/undergraduate/",
)
_NAV_URL_HINTS = (
    "/study",
    "/course",
    "/program",
    "/academ",
    "/facult",
    "/school",
    "/department",
    "/undergrad",
    "/postgrad",
)
_COURSE_TEXT = re.compile(
    r"\b(bachelor|master|phd|doctor(?:ate)?|diploma|certificate|associate|"
    r"undergrad(?:uate)?|postgrad(?:uate)?|MBA|MSc|MA|BA|BSc|BEng|MEng)\b",
    re.I,
)
# Host-specific *brand* acronyms that name a degree program rather than a
# discipline — VIT uses BITS (Bachelor of IT & Systems), MITS (Master of
# IT & Systems), and BBus (Bachelor of Business). These are degree-
# qualifier-equivalent for the universities that use them, so a link
# whose anchor text contains one is a real course detail page even when
# its URL slug looks superficially category-shaped (e.g.
# /courses/bits-cybersecurity is a real course, not a discipline index).
# Word-boundary anchored to avoid matching incidental substrings ("8-bit
# ADC", "bits and pieces"). Mirrors the host-slug list in
# `home_page_redirect._HOST_CATEGORY_SLUGS` — keep the two in sync.
_COURSE_BRAND_TEXT = re.compile(r"\b(BITS|MITS|BBus)\b", re.I)

# Promotional card / CTA link text: long blurb ending in "LEARN MORE" /
# "ENQUIRE" / "APPLY NOW" etc.  These sometimes contain degree keywords
# (e.g. "…offered in the Bachelor of Science… LEARN MORE") so they pass
# the _COURSE_TEXT check, but are NOT individual course detail pages.
# Max real course-name length is ~80 chars; anything ≥ 120 chars is
# almost always a promotional blurb.
_PROMO_TEXT_RE = re.compile(
    r"(learn\s+more|enquire(?:\s+now)?|apply\s+now|find\s+out\s+more|"
    r"click\s+here|get\s+started|read\s+more)\s*$",
    re.I,
)
# Prefix patterns that UK CMS sites embed before the course name in anchor text,
# e.g. "Read moreBA (Hons) Fashion Design" or "Read more about Business".
# Strip them so the cleaned name is stored in `found`, not the full raw anchor.
_PROMO_PREFIX_RE = re.compile(
    r"^(read\s+more(?:\s+about)?|learn\s+more(?:\s+about)?|"
    r"find\s+out\s+more|view\s+details?)\s*",
    re.I,
)
_MAX_COURSE_NAME_LEN = 120  # chars — real course titles are shorter
_JUNK_TEXT = re.compile(
    r"^(home|about|contact|news|events?|search|menu|login|sign\s*in|"
    r"apply\s*now|read\s*more|learn\s*more|view\s*all|see\s*all|"
    r"enquire|enquire\s*now|enquiry|enquiries|"
    r"register|register\s*now|register\s*here|"
    r"find\s*out\s*more|click\s*here|get\s*started|"
    # CSU (and other SPA sites) produce bare section-header link text
    # like "Undergraduate" / "Postgraduate" as nav anchors — these are
    # never course names and must be blocked here so the BFS candidate
    # count stays accurate and the sitemap-fallback threshold fires.
    r"undergraduate|postgraduate|"
    # Bare study-load words: INTI fee tables produce "Part Time" / "Full Time"
    # as standalone anchor text for column headers — they are never course names.
    r"part[\s\-]?time|full[\s\-]?time|"
    r"courses?|programs?|degrees?|study|explore)$",
    re.I,
)

# PR-5 Bug 4: nav/admin/news/marketing URL substrings that are NEVER
# course detail pages. Ported from Node `excludePatterns` (routes/
# scrape.ts:6553-6566) plus the explicit Torrens regression patterns:
# /stories/, /studying-with-us/, /student-support/, /student-showcase/,
# /success-coaches/, /why-study-with-us/. Without this filter, the
# discovery BFS staged 22 "courses" for Torrens of which most were nav
# or news (job_..., university_id=3).
_NON_COURSE_URL_PATTERNS: tuple[str, ...] = (
    "/accommodation", "/student-life", "/campus-life", "/campus-map",
    "/campus-tour", "/apply/", "/application/", "/contact",
    "/about-us", "/about/", "/news/", "/newsroom/", "/events/",
    "/event/", "/stories/", "/story/", "/search", "/category/", "/tag/",
    "/blog/", "/blogs/", "/staff/", "/faculty-profile", "/research/",
    "/library/", "/scholarships", "/support/", "/services/",
    "/student-support", "/student-showcase", "/success-coaches",
    "/why-study-with-us", "/why-choose", "/info-night", "/open-day",
    "/virtual-info", "/keydates", "/key-dates", "/career-finder",
    "/testimonials", "/study/why-", "/studying-with-us/",
    "/all-courses", "/browse-courses", "/explore-courses",
    # CSU regression (T007): these path prefixes generated 6 of the 7
    # garbage staged rows (nav sections, career-browsing pages, and a
    # short-course finder that hides behind a JS filter UI).
    # "/information-for/" — /information-for/undergraduate-students etc.
    # "/why-"            — /why-charles-sturt/our-rankings etc. (catches
    #                      any /why-<brand>/ marketing section, not just
    #                      the already-listed /why-study-with-us exact).
    # "/career-area/"    — CSU by-career course-browsing sidebar pages.
    # "/find-courses/"   — CSU JS-rendered short-course filter UI.
    "/information-for/", "/career-area/", "/find-courses/",
    # "/why-" matches any URL that contains the substring "/why-" —
    # i.e. any path segment that starts with "why-".  Real university
    # course pages never use a slug beginning with "why-" (they use
    # degree-qualifier prefixes: bachelor-*, master-*, graduate-*, etc.),
    # so the false-positive risk is effectively zero.  The leading slash
    # prevents matching "elearning/anywhere" (no "why-" substring) while
    # still catching /why-charles-sturt/…, /why-choose-csu/…, etc.
    "/why-",
    # KBS MBA specialisations overview page — not a real course, just a list
    # of MBA specialisation tracks.  Both British and American spellings kept.
    "/two-specialisations", "/two-specializations",
    # ECU / generic: study-area browsing pages (not individual course pages).
    # Real ECU courses are at /degrees/courses/NAME, not /degrees/study-areas/NAME.
    "/study-areas/", "/study-area/",
    "/subject-areas/", "/subject-area/",
    "/discipline-areas/", "/discipline-area/",
    "/fields-of-study/", "/field-of-study/",
    "/areas-of-study/", "/area-of-study/",
    # JCU-style "linkassets" pages: /courses/<level>/linkassets/<subject>
    # These are subject-area category listing pages, not individual course detail
    # pages.  Every URL containing /linkassets/ is a category hub — they list
    # multiple courses ("Explore your study options in Engineering…") but carry
    # no fee, IELTS, or degree-level data for any individual course.
    "/linkassets/",
    # NOTE: "/our-courses/" and "/our-programs/" were removed from this list.
    # Some universities (e.g. ASA Institute) publish individual course detail
    # pages under /our-courses/<course-slug> — blocking the whole prefix
    # prevented those courses from being added as candidates.  The listing
    # pages themselves (/our-courses/ and /our-programs/) are correctly
    # rejected by _is_category_landing() and _JUNK_LAST_SEG_RE, so removing
    # them here does not risk staging listing pages as courses.
    # Generic marketing / info page indicators (slash-bounded so partial
    # path segments like /discover-X are not accidentally blocked).
    "/explore/", "/discover/",
    "/how-to-apply/", "/how-to-enrol/",
    "/fees-and-scholarships/", "/fees-and-costs/",
    "/international-students/info",
    "/student-experience/",
    "/life-at-",
    "/campus/",
    # Audience / info pages that are never course detail pages
    "/parents-and-carers", "/for-parents", "/parents/",
    "/interstate/", "/interstate-students/",
    "/high-achiever", "/high-achievers/",
    "/starting-at-the-university", "/starting-university",
    "/international-partners/", "/agent-partners/", "/agent-resources/",
    "/learning-abroad/", "/exchange-programs/",
    "/unigo", "/study-tours/", "/study-tour/",
    # Short-course category/search pages (NOT individual short-course pages)
    "/short-courses/category/", "/short-courses/topic/",
    # UTAS orientation / prep program info hubs
    "/orientation-program", "/orientation/",
    "/university-preparation", "/pathway-college",
    # ACU / generic: research school nav pages discovered via nav crawl
    # that look like course links but are hub/listing pages.
    "/research-and-enterprise/",
    "/graduate-research-school/",
    "/graduate-research/",
    # ACU / generic: admission pathway and English pathway listing pages.
    # Individual pathway courses sometimes appear under /course/ instead,
    # so only the broad programme-listing paths are blocked here.
    "/admission-pathways/",
    "/english-and-pathway-programs/",
    "/pathway-programs/",
    "/pathway-program/",
    # Industry engagement / partnership pages that are never individual
    # course detail pages.
    "/industry-engagement/",
    "/industry-opportunities/",
    # Bond University: experience/marketing hub pages that sit under /study/
    # and are therefore picked up by the /study/ URL hint even though they
    # are never real course detail pages.
    "/experience-bond-for-yourself/",
    # Bond / generic: sport pages are never course detail pages.
    "/sport/",
    # Bond / generic: important-information, key-information pages
    # (regulatory / disclaimer content, not course catalogues).
    "/important-information/",
    "/key-information/",
    # UTAS CMS binary asset paths — PDF course guides / brochures
    # published at /__data/assets/pdf_file/... — not HTML pages.
    "/__data/assets/",
    # PDF URLs — any URL containing ".pdf" is a document file, never a
    # real course detail page.  Early rejection prevents the BFS from
    # enqueuing PDF links found on faculty listing pages.
    ".pdf",
    # UTAS certificate study-type category hub.
    "/study/certificates",
    # UTAS study-info/lifestyle pages — never CRICOS course detail pages.
    # Real UTAS course pages always use /courses/<faculty>/courses/<slug>.
    "/study/learning-abroad",
    "/study/interstate",
    "/study/areas/",
    "/study/international",
    "/study/online",
    "/study/sustainability",
    "/study/parents-and-carers",
    "/study/starting-at-the-university",
    # NOTE: /study/undergraduate and /study/postgraduate were previously here
    # but caused false-positive blocks on universities (e.g. ARU, ULaw) that
    # publish real course pages under those prefixes.  They are now in the
    # per-university YAML block_url_patterns for UTAS and Flinders respectively.
)

# Host-specific exceptions for _NON_COURSE_URL_PATTERNS.
# Maps hostname → frozenset of pattern strings to skip for that host.
# Use this when a pattern was added for one university's structure but
# falsely blocks real course pages on another university with a similar
# path convention.
# NOTE: /study/undergraduate (UTAS) and /study/postgraduate (Flinders) exceptions
# for ARU and ULaw were removed here because those two patterns were moved out of
# the global list entirely into per-university YAML block_url_patterns.
_NON_COURSE_URL_HOST_EXCEPTIONS: dict[str, frozenset[str]] = {}

# Last-segment junk suffix regex (Node routes/scrape.ts:5540) — even
# under a "course-y" parent path, segments ending in these words are
# always info pages, not real courses (e.g. /courses/scholarships,
# /degrees/open-day, /programs/info-night).
_JUNK_LAST_SEG_RE = re.compile(
    r"(scholarships?|jobs?|internships?|employment|career|life|"
    r"accommodation|sport|news|events?|blogs?|faq|help|support|overview|"
    r"guide|information|handbook|tips|process|pathway|pathways?|"
    r"class(?:es)?|fair|expo|hub|community|connect|network|info-night|"
    # "story" must be a slug word, not the suffix of a subject such as
    # "history". Keep editorial /student-story and /stories excluded.
    r"open-day|keydates?|key-dates?|(?<![a-z0-9])stor(?:y|ies)|testimonials?|"
    r"two-specialisations?|two-specializations?|specialisations?|specializations?|"
    # Application / enrolment admin pages — never real course detail pages.
    r"refund|refund-request|refund-request-form|"
    r"application|application-form|application-form-new-students|"
    r"application-form-returning-students|"
    r"enrolment|enrollment|enrol|enroll|"
    r"orientation|induction|"
    r"enquire|enquiry|enquiries|contact-us|"
    # ACU / generic: research hub pages whose last path segment is a nav
    # keyword rather than a course slug (projects, supervisors, engagement).
    r"projects?|supervisors?|engagement|opportunities|"
    # Bond / generic: programme-finder / course-finder tool pages.
    r"program-finder|programme-finder|course-finder|"
    # Bond: study-area category hub pages (e.g. /study/our-study-areas/X).
    r"our-study-areas|study-areas?)$",
    re.I,
)

# Top-level catalogue path segments. A URL of shape
# /<one of these>/<single-segment-without-degree-qualifier> is a
# category landing page (e.g. /courses/design, /programs/business),
# not a real course detail page.
_CATEGORY_BASE_SEGMENTS: frozenset[str] = frozenset({
    "courses", "course", "programs", "programmes", "programme", "program",
    "degrees", "degree", "study",
})


# Bug 2: Drupal CMS publishes every node at both a human-readable clean URL
# (/courses/master-of-business) AND a numeric node alias (/node/12345).
# Both URLs appear as hrefs in the course listing, causing the BFS to stage
# the same course twice (different URL → not caught by the URL-keyed dedup).
# Reject /node/<digits> URLs here so only the canonical clean URL is kept.
_DRUPAL_NODE_RE = re.compile(r"/node/\d+(/|$)", re.I)

# Some universities (e.g. SCU) publish every course at BOTH a /2026/ and a
# /2027/ URL. Both land in ``found`` as separate candidates, consuming the
# 200-slot budget and creating duplicate staged rows. Collapse them: keep
# only the URL with the highest year.
_YEAR_SUFFIX_RE = re.compile(r"/20(\d{2})(?:/|$)")

# Some universities (e.g. ACU) publish a live canonical course URL at
# /course/<slug> AND archived handbook URLs at /handbook/handbook-YYYY/course/<slug>
# for every year going back to 2021. The sitemap returns all of them; without
# deduplication the same course is staged 4–6 times with stale data.
# Canonical = strip the /handbook/handbook-YYYY/ prefix; prefer the live URL
# (no year) over any handbook URL, and the highest year among handbook-only sets.
_HANDBOOK_YEAR_RE = re.compile(r"/handbook/handbook-20(\d{2})/", re.I)


def _dedup_year_variants(items: list[dict]) -> list[dict]:
    """Collapse year-specific URL variants, keeping the highest / most canonical.

    Two classes of variant are handled:

    1. **Handbook-prefix URLs** (e.g. ACU `/handbook/handbook-2022/course/<slug>`)
       vs. live `/course/<slug>`.  The canonical form is the URL with the handbook
       prefix stripped.  Preference order: live URL > highest-year handbook URL.

    2. **Path-embedded year suffix** (e.g. SCU `/course/2026/`, `/course/2027/`)
       → keep only the highest year.

    URLs that match neither pattern pass through unchanged.
    """
    # ── Pass 1: handbook-prefix dedup ────────────────────────────────────────
    handbook_groups: dict[str, list[tuple[int, dict]]] = {}
    after_pass1: list[dict] = []

    for item in items:
        url = item.get("url", "")
        m = _HANDBOOK_YEAR_RE.search(url)
        if m:
            # Canonical URL: replace /handbook/handbook-YYYY/ with /
            canonical = url[: m.start()] + "/" + url[m.end():]
            year = int(m.group(1))
            handbook_groups.setdefault(canonical, []).append((year, item))
        else:
            after_pass1.append(item)

    # For each handbook group: prefer the live canonical URL if it already
    # exists in after_pass1; otherwise rewrite the handbook URL to the
    # canonical live URL so the extractor fetches the real course page
    # instead of the archived handbook copy.  ACU's sitemap often lists
    # only handbook-prefixed variants (e.g. /handbook/handbook-2025/course/
    # <slug>) without a corresponding live /course/<slug> entry; keeping the
    # handbook URL means the extractor receives minimal or template HTML
    # instead of the full course detail page.
    live_url_set = {item.get("url", "") for item in after_pass1}
    for canonical, variants in handbook_groups.items():
        if canonical in live_url_set:
            # Live URL is already in the result; all handbook duplicates dropped.
            continue
        best_year_item = max(variants, key=lambda t: t[0])[1]
        # Rewrite to canonical (live) URL — strip the /handbook/handbook-YYYY/
        # prefix so the extractor fetches the authoritative course page.
        canonical_item = dict(best_year_item)
        canonical_item["url"] = canonical
        after_pass1.append(canonical_item)

    # ── Pass 2: path-embedded year suffix dedup (SCU-style) ──────────────────
    groups: dict[str, list[tuple[int, dict]]] = {}
    non_year: list[dict] = []

    for item in after_pass1:
        url = item.get("url", "")
        m = _YEAR_SUFFIX_RE.search(url)
        if m:
            # Dedup key = prefix-before-year + suffix-after-year so that
            # year-in-middle URLs (e.g. /courses/2026/<slug>) correctly group
            # per slug, not per listing page.  Year-at-end URLs (SCU-style:
            # /course/<slug>/2026) have an empty suffix so key == base,
            # preserving the original behaviour.
            prefix = url[: m.start()]
            suffix = url[m.end():]
            key = (prefix + "/" + suffix) if suffix else prefix
            groups.setdefault(key, []).append((int(m.group(1)), item))
        else:
            non_year.append(item)

    result = non_year[:]
    for variants in groups.values():
        best = max(variants, key=lambda t: t[0])
        result.append(best[1])
    return result


def _is_known_non_course_url(url: str) -> bool:
    """True when the URL matches a hard-coded blocklist of nav/admin/
    news/marketing patterns. Source of truth for keeping site nav out
    of the staged-courses table."""
    lurl = url.lower()
    # Drupal node aliases (e.g. /node/12345) are always duplicates of the
    # corresponding clean URL — drop them at discovery time (Bug 2).
    if _DRUPAL_NODE_RE.search(url):
        return True
    # Host-specific exceptions: some patterns were added for one university
    # but falsely block real course pages on other universities with similar
    # path conventions. Skip those patterns for the host in question.
    try:
        _exc_host = urlparse(url).netloc.lower()
        _host_exc = _NON_COURSE_URL_HOST_EXCEPTIONS.get(_exc_host, frozenset())
    except Exception:
        _host_exc = frozenset()
    if any(p in lurl for p in _NON_COURSE_URL_PATTERNS if p not in _host_exc):
        return True
    try:
        path = urlparse(url).path.lower()
    except Exception:
        return False
    last = path.rstrip("/").rsplit("/", 1)[-1]
    if last and _JUNK_LAST_SEG_RE.search(last):
        return True
    return False


def _normalize_url_for_dedup(url: str) -> str:
    """Return the shared identity key used by every scraper phase."""
    return canonical_course_url_key(url)


def _is_category_landing(url: str) -> bool:
    """True for `/<catalogue>/<single-segment>` URLs whose final segment
    has no degree qualifier — i.e. category index pages like
    /courses/design, /programs/business, /degrees/health.

    Also handles 3-segment paths like /study/degrees-and-courses/arts
    (UniSQ discipline pages) and 4-segment sub-discipline paths like
    /study/degrees-and-courses/arts-and-communication/communication
    (UniSQ sub-discipline pages) where the first segment is a catalog root
    and the last segment carries no degree qualifier. The BFS uses this
    to (a) reject them from the candidate set and (b) enqueue them for
    drill-in so their listed courses are harvested. Mirrors Node's
    ``isShallowCatalogPath`` (routes/scrape.ts:5535-5544).
    """
    try:
        path = urlparse(url).path.lower().rstrip("/")
    except Exception:
        return False
    parts = [p for p in path.split("/") if p]
    if len(parts) == 2:
        if parts[0] not in _CATEGORY_BASE_SEGMENTS:
            return False
        last = parts[1].replace("-", " ").replace("_", " ")
        return not _COURSE_TEXT.search(last)
    # 3-segment paths: e.g. /study/degrees-and-courses/arts-and-communication
    # (UniSQ discipline landing pages). First segment must be a catalog root;
    # last segment must carry no degree qualifier for it to be a drill-in
    # category rather than a real course detail page.
    if len(parts) == 3:
        if parts[0] not in _CATEGORY_BASE_SEGMENTS:
            return False
        last = parts[2].replace("-", " ").replace("_", " ")
        return not _COURSE_TEXT.search(last)
    # 4-segment paths: only applies to /study/degrees-and-courses/<area>/<sub>
    # (UniSQ sub-discipline pages). Restricted to the 'study' prefix so that
    # deeper /courses/<area>/<course>/<detail> paths are NOT treated as
    # category landings — they are real course pages already drilled into.
    if len(parts) == 4 and parts[0] == "study":
        last = parts[3].replace("-", " ").replace("_", " ")
        return not _COURSE_TEXT.search(last)
    # JCU-style linkassets pages: /courses/<level>/linkassets/<subject>
    # e.g. /courses/postgraduate/linkassets/engineering — always a category hub,
    # never an individual course page (these pages list many courses under a
    # subject area heading like "Explore your study options in Engineering").
    if len(parts) == 4 and parts[2] == "linkassets":
        return True
    return False


class _LinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []  # (href, text)
        self._current_href: str | None = None
        self._current_text: list[str] = []
        # Track depth inside tags whose text content we should ignore
        # (SVG <style> blocks, <script> blocks).
        self._skip_depth: int = 0
        self._skip_tags: frozenset[str] = frozenset({"style", "script", "svg"})

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag in self._skip_tags:
            self._skip_depth += 1
        if tag == "a":
            href = next((v for (k, v) in attrs if k == "href" and v), None)
            if href:
                self._current_href = href
                self._current_text = []

    def handle_data(self, data: str) -> None:
        if self._current_href is not None and self._skip_depth == 0:
            self._current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in self._skip_tags and self._skip_depth > 0:
            self._skip_depth -= 1
        if tag == "a" and self._current_href is not None:
            text = re.sub(r"\s+", " ", "".join(self._current_text)).strip()
            self.links.append((self._current_href, text))
            self._current_href = None
            self._current_text = []


# Funnelback / Squiz Search widgets (Ulster, and other UK/AU unis whose
# course search is Funnelback-powered) render course links as a search
# redirect rather than a direct anchor to the page, e.g.:
#   https://www.ulster.ac.uk/s/redirect?collection=...&url=<url-encoded target>
# Every href-collection loop resolves the anchor and then strips the query
# string for dedup — which collapses every such link to the bare
# `/s/redirect` path, at which point the allow_url_patterns filter
# (expecting `/courses/\d{6}/...`) never matches ANY link and discovery
# silently returns zero course candidates even though the browser
# successfully rendered the listing page (handoff: Ulster job_ec86dc5866cb,
# 2026-07-03).
_FUNNELBACK_REDIRECT_RE = re.compile(r"/s/(?:redirect|search)\b", re.I)


def _unwrap_funnelback_redirect(url: str) -> str:
    """Return the real target URL if ``url`` is a Funnelback/Squiz search
    redirect link; otherwise return ``url`` unchanged.

    Looks for a ``url=`` (or ``URL=``) query param on a path containing
    ``/s/redirect`` or ``/s/search`` and URL-decodes it. Falls back to the
    original URL on any parse error or if the decoded value isn't itself
    an absolute http(s) URL, so a non-Funnelback link is never mangled.
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return url
    if not _FUNNELBACK_REDIRECT_RE.search(parsed.path):
        return url
    qs = parse_qs(parsed.query)
    inner = (qs.get("url") or qs.get("URL") or [None])[0]
    if not inner:
        return url
    try:
        inner = unquote(inner)
    except Exception:
        return url
    return inner if inner.startswith(("http://", "https://")) else url


def _resolve(href: str, base: str, origin: str) -> str | None:
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
        return None
    full = urljoin(base, href).split("#")[0]
    full = _unwrap_funnelback_redirect(full)
    if not full.startswith(origin):
        return None
    # Guard against doubled query params (ECU/Funnelback: the pagination JS
    # on a rendered page appends start_rank + all other params to the current
    # URL's query string instead of replacing it, producing URLs like
    # ?collection=X&collection=X&start_rank=81&waitFor=3000&waitFor=3000.
    # These pass both dedup checks (different exact string and different
    # normalized form from the pre-seeded clean URL) so they enter the BFS
    # queue and, when fetched via Scrape.do render=true, can hang for 80s+
    # blowing the 300s discovery budget.  Duplicate query params are always
    # a URL-generation bug — no valid page URL ever needs the same key twice.
    try:
        _qs_keys: list[str] = [k for k, _ in parse_qsl(urlparse(full).query, keep_blank_values=True)]
        if len(_qs_keys) != len(set(_qs_keys)):
            return None  # doubled param — silently reject
    except Exception:  # noqa: BLE001
        pass
    return full


def _looks_like_course(url: str, text: str) -> bool:
    # PR-5 Bug 4 + Bug 5: hard reject nav/news/admin URLs and shallow
    # category landings (e.g. /courses/design) BEFORE the URL-hint
    # check would otherwise accept them. Without these filters the
    # Torrens scrape staged 22 candidates of which most were nav,
    # news, or category indexes — and missed the real 152 courses
    # because the category landings were leaves instead of being
    # drilled.
    if _is_known_non_course_url(url):
        return False
    if _is_category_landing(url):
        # Anchor-text override: when the URL slug looks category-shaped
        # but the link text contains a degree qualifier (Bachelor, MBA,
        # …) or a host-specific brand acronym (BITS, MITS, BBus), the
        # link is actually a real course detail page and the URL-shape
        # heuristic is a false positive. Without this override, VIT's
        # /courses/bits-cybersecurity (anchor "BITS - Cybersecurity")
        # was silently rejected by the category-landing filter even
        # though the BITS expansion explicitly fetched the page to
        # harvest it — the regression that surfaced as the
        # `test_expand_merges_new_candidates` failure.
        if text and (
            _COURSE_TEXT.search(text) or _COURSE_BRAND_TEXT.search(text)
        ):
            pass  # fall through to the URL-hint / text-match acceptance
        else:
            return False
    # Reject promotional-card / CTA link text regardless of URL.
    # Real course names are short; blurbs ending in "LEARN MORE" / "ENQUIRE"
    # are marketing cards and must never be treated as course pages even if
    # their anchor text happens to contain a degree keyword.
    if text and (
        len(text) > _MAX_COURSE_NAME_LEN
        or _PROMO_TEXT_RE.search(text)
    ):
        return False
    lurl = url.lower()
    if any(h in lurl for h in _COURSE_URL_HINTS):
        return True
    if text and not _JUNK_TEXT.match(text) and (
        _COURSE_TEXT.search(text) or _COURSE_BRAND_TEXT.search(text)
    ):
        return True
    return False


def _is_nav(url: str) -> bool:
    lurl = url.lower()
    return any(h in lurl for h in _NAV_URL_HINTS)


_SITEMAP_FALLBACK_THRESHOLD = 5

# Hosts where the BFS HTTP crawl structurally misses courses because
# category listing pages are JS-rendered SPAs (0 anchor-based course links
# in static HTML).  For these universities we ALWAYS merge sitemap results
# with BFS candidates — even when BFS exceeded the fallback threshold — so
# that courses only discoverable from the sitemap (e.g. Torrens design,
# arts) are not silently omitted.
_ALWAYS_SITEMAP_SUPPLEMENT_HOSTS: frozenset[str] = frozenset({
    "www.torrens.edu.au",
    "torrens.edu.au",
    # CDU: course listing pages are JS-rendered (Angular SPA injected into
    # #js-automated-course-list-<id> anchors).  BFS static HTML only finds
    # category overview pages (/study/accounting, /study/arts, …) and never
    # reaches the actual course detail pages.  Supplementing with the sitemap
    # is the lowest-cost fix: CDU's sitemap contains direct course page URLs.
    "www.cdu.edu.au",
    "cdu.edu.au",
    # AUT: has ~12 study-area faculties. The BFS start_url (/study) links to
    # both faculty listing pages AND info pages (entry requirements, semester
    # dates, parents info, etc.). In practice the BFS burns the 25-page budget
    # on info pages before it can visit all faculty listing pages — only the
    # first two alphabetically (architecture, art-design) are reached. The
    # sitemap supplement catches all remaining courses across all faculties.
    "www.aut.ac.nz",
    "aut.ac.nz",
    # ACU: the BFS start_url (/courses) yields only ~4 candidates (two
    # marketing sub-pages that the guard blocks, one research-school page,
    # and the start URL itself). This is well below the sitemap-fallback
    # threshold, so the sitemap already fires. However, always merging ensures
    # the sitemap runs even in edge cases where BFS finds slightly more pages.
    # The _dedup_year_variants canonical-URL rewrite handles the conversion
    # of handbook-prefixed sitemap URLs → live /course/<slug> URLs.
    "www.acu.edu.au",
    "acu.edu.au",
})


async def discover_course_links(
    start_url: str,
    *,
    max_pages: int = 25,
    max_courses: int = 200,
    emit=None,
    _blocked_fee_urls_sink: list | None = None,
    discovery_config=None,  # DiscoveryConfig | None — avoids circular import
    scrape_url: str | None = None,  # university's main homepage URL; used for cross-domain Funnelback extraction
) -> list[dict]:
    """BFS crawl from ``start_url`` with rule-based page-type classification
    and a sitemap fallback when the crawl yields too few candidates.

    Returns ``[{url, name}]`` for each course-like link, deduped by URL.

    Pipeline:

    1. BFS-crawl from ``start_url``. For each fetched page, run the
       rule-based classifier (:func:`page_type.classify_page`) — when a
       page is identified as a real course-detail page we DO NOT follow
       its navigation links (would waste the per-page budget on
       guaranteed dead ends). Listing/unknown pages contribute their
       course links and may have nav links followed at depth 0.
    2. If the crawl produces fewer than
       :data:`_SITEMAP_FALLBACK_THRESHOLD` candidates, probe the
       institution's ``sitemap.xml`` (and ``robots.txt`` for non-standard
       sitemap locations). New, deduped course URLs are merged in.

    ``emit`` is an optional async callable ``emit(event, message, **kwargs)``
    used to stream per-page progress into the runtime log so the UI panel
    can show what discovery is doing turn-by-turn. When ``None`` the crawler
    is silent (preserves the existing test signature).
    """
    # Lazy imports — avoid a circular import via discovery → sitemap →
    # discovery (sitemap reuses our regex constants).
    from app.services.scraper.page_type import classify_page
    from app.services.scraper.sitemap import discover_from_sitemap
    from app.services.scraper.home_page_redirect import (
        _is_home_page,
        detect_course_listing_page,
        expand_course_list_with_categories,
    )

    parsed = urlparse(start_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    from app.services.scraper.directory_catalogue import (
        collect_directory_catalogue, directory_roots, DirectoryCatalogueIncomplete,
    )
    _directory_roots = (
        directory_roots(getattr(discovery_config, "seed_urls", None) or [])
        if getattr(discovery_config, "official_catalogue_fallback", False) else []
    )
    if _directory_roots:
        from app.services.scraper.config.schema import UniConfig
        directory_config = UniConfig(
            slug="official-directory", name="Official subject directories",
            base_url=scrape_url or origin, scrape_url=scrape_url or origin,
            discovery=discovery_config,
        )
        directory = await collect_directory_catalogue(
            _directory_roots, scrape_url or origin, directory_config,
            max_pages=max_pages, max_candidates=max_courses, emit=emit,
        )
        if not directory.complete:
            raise DirectoryCatalogueIncomplete(directory)
        if emit:
            await emit(
                "status",
                f"[DIRECTORY] Complete configured-directory traversal: "
                f"{len(directory.pages)} pages, {len(directory.candidates)} candidates. "
                "University-wide coverage outside these directories is not established.",
                phase="discover", kind="directory_complete",
            )
        return directory.candidates

    # Time-budget tracking (Cardiff job_72d3725aea12, 2026-07-06): this
    # function is wrapped in `asyncio.wait_for(..., timeout=discovery_phase_
    # timeout_s)` by the caller. Without an internal notion of the deadline,
    # the BFS loop's per-URL retry policy (initial attempt + 1s-sleep retry
    # + optional bare-URL retry, each up to discovery_page_fetch_timeout_s)
    # can burn almost the ENTIRE outer deadline on a handful of seed URLs
    # that are all genuinely unreachable (e.g. Scrape.do itself timing out
    # against a Cloudflare-blocked host) — 3 seed URLs x 2 attempts x 45s
    # ate 270 of the 300s budget, leaving only ~27s before the deadline
    # fired, not enough time for even the first sitemap-fallback probe to
    # return. Track the deadline so retries taper off, and the sitemap
    # fallback bails out cleanly (clear log) instead of getting silently
    # cut off mid-fetch by the outer wait_for.
    _discovery_timeout_s = float(
        getattr(discovery_config, "discovery_phase_timeout_s", None)
        or settings.discovery_phase_timeout_s
    )
    _discovery_deadline = time.monotonic() + _discovery_timeout_s
    _SITEMAP_FALLBACK_MIN_BUDGET_S = 30

    def _remaining_budget_s() -> float:
        return _discovery_deadline - time.monotonic()

    # Cardiff "doesn't scrape at all" (2026-07-06, post job_a2b4e95ec235):
    # the fix above tapers retries, but every attempt was STILL being cut
    # off before it could ever succeed. Root cause: when
    # discovery.scrape_do_skip_fallbacks is set, every discovery-phase fetch
    # goes straight to Scrape.do (fetch_html_scrape_do uses its own internal
    # httpx client with timeout=90s — see http_fetcher.py). The generic
    # discovery_page_fetch_timeout_s (45s) was cutting the call off via
    # asyncio.wait_for *before* Scrape.do's own 90s client timeout could
    # even fire, so a legitimately-slow-but-successful ~60-85s Scrape.do
    # response was thrown away as a "timeout" on every single attempt —
    # 0 successful fetches, ever, for a Cloudflare-Enterprise host that
    # requires Scrape.do. Give those fetches enough room to actually
    # complete (matches the internal client's own ceiling + margin).
    _disc_uses_scrape_do = bool(
        getattr(discovery_config, "scrape_do_skip_fallbacks", False)
    )
    _page_fetch_timeout_s: float = (
        95.0 if _disc_uses_scrape_do else float(settings.discovery_page_fetch_timeout_s)
    )

    # Diagnostic (2026-07-03, Ulster job_ec86dc5866cb re-run): a per-uni YAML
    # can document `discovery.sitemap_url` in a comment without the key
    # actually being set (silent config-authoring mistake) — the code then
    # correctly, but confusingly, falls through to generic sitemap probing.
    # Log the resolved value unconditionally at discovery start so a stall
    # report can tell "sitemap_url=None despite YAML claiming one" apart
    # from "stale worker code" in a single run, without needing to add
    # print statements after the fact.
    _resolved_sitemap_url = (
        getattr(discovery_config, "sitemap_url", None)
        if discovery_config is not None
        else None
    )
    log.info(
        "discover_course_links: origin=%s resolved_sitemap_url=%r",
        origin,
        _resolved_sitemap_url,
    )
    if emit:
        await emit(
            "status",
            f"[DISCOVER] config: resolved sitemap_url={_resolved_sitemap_url!r}",
            phase="discover",
            kind="config_resolved",
        )

    # ── Home-page → course-listing redirect (T001) ──────────────────────
    # When the caller hands us the marketing home page (path is "/" or
    # empty), VIT-style universities won't yield any course links from
    # the home-page DOM. Detect the real catalogue URL via HEAD-probe +
    # link-scan and switch start_url before BFS begins. Without this,
    # the Python crawler used to fall back to the sitemap (yielding ~24
    # candidates) instead of using the per-listing pagination Node uses
    # (yielding ~30).
    _skip_home_redirect = bool(
        getattr(discovery_config, "skip_home_page_redirect", False)
    )
    if _is_home_page(start_url) and not _skip_home_redirect:
        home_html = await fetch_html(start_url) or ""
        redirect = None
        try:
            redirect = await detect_course_listing_page(start_url, home_html, emit=emit)
        except Exception as exc:  # noqa: BLE001
            log.warning("home_page_redirect failed for %s: %s", start_url, exc)
        if redirect and redirect != start_url:
            start_url = redirect
            parsed = urlparse(start_url)
            origin = f"{parsed.scheme}://{parsed.netloc}"
    elif _is_home_page(start_url) and _skip_home_redirect:
        log.info(
            "[DISCOVER] skip_home_page_redirect=True — skipping live homepage "
            "fetch and catalogue-path probes for %s",
            start_url,
        )

    # ── Cross-origin Funnelback candidate origins ───────────────────────────
    # When the BFS is seeded from a cross-domain search provider (e.g.
    # Funnelback on latr-search.funnelback.squiz.cloud for La Trobe), scrape.do
    # fetches each seed page and the full HTML contains 50 course links wrapped
    # in Funnelback redirects (search.latrobe.edu.au/s/redirect?url=<latrobe>).
    # _resolve() drops these because the unwrapped URL is on the university's
    # own domain, not the BFS origin (squiz.cloud). Track the university's main
    # domain as a secondary "candidate origin" so the BFS listing-page pass
    # can extract those links directly to found without traversing latrobe.edu.au.
    _extra_candidate_origins: tuple[str, ...] = ()
    if scrape_url:
        _su_parsed = urlparse(scrape_url)
        _su_origin = f"{_su_parsed.scheme}://{_su_parsed.netloc}"
        if _su_origin.rstrip("/") != origin.rstrip("/"):
            _extra_candidate_origins = (_su_origin,)
            log.info(
                "[DISCOVER] cross-origin Funnelback extraction enabled: "
                "BFS origin=%s, extra_candidate_origin=%s",
                origin,
                _su_origin,
            )

    queue: list[tuple[str, int]] = [(start_url, 0)]
    visited: set[str] = set()
    # Normalized URL set for deduplication: strips non-essential query params
    # (e.g. ?studentType=international) so the same page isn't fetched twice
    # — once from a pre-seed with the param and once from a plain link without.
    visited_normalized: set[str] = set()
    found: dict[str, str] = {}

    # UOW: course listing paginates across ~62 pages (?page=N).  The BFS
    # cap of 25 nav pages only sees pages 1–3 and the "last" link (page 62),
    # leaving pages 4–61 unvisited.  Pre-seed all pagination pages so the
    # crawler fetches every listing page within its budget.
    _uow_hosts = ("www.uow.edu.au", "uow.edu.au")
    if parsed.netloc in _uow_hosts and "/study/courses" in (parsed.path or ""):
        _uow_base = f"{parsed.scheme}://{parsed.netloc}/study/courses/"
        for _pg in range(2, 71):
            _seed = f"{_uow_base}?page={_pg}"
            if _seed not in visited:
                queue.append((_seed, 0))

    # Flinders: the general listing (/study/courses) puts 334 unique URLs on
    # one page but orders pure Master courses after position 255, beyond the
    # default max_courses=200 cap.  Pre-seed the postgraduate international
    # filter page so the BFS harvests all ~54 pure Master courses regardless
    # of the cap on the general listing.
    _flinders_hosts = ("www.flinders.edu.au", "flinders.edu.au")
    if parsed.netloc in _flinders_hosts:
        _pg_seed = f"{parsed.scheme}://{parsed.netloc}/study/courses?level=postgraduate&student=international"
        if _pg_seed not in visited:
            queue.append((_pg_seed, 0))

    # UniSQ: pre-seed the main listing page AND each known discipline
    # landing page so the BFS drills directly into discipline containers and
    # harvests the real individual course URLs inside them.  Without these
    # seeds the BFS only reaches the top-level listing page, which links to
    # discipline-category pages; those discipline pages are correctly
    # identified as category landings (3-segment path, no degree keyword)
    # and enqueued for drill-in, but the `max_pages` budget can be exhausted
    # before they are all visited unless they are pre-seeded at depth 0.
    # NOTE: /study/degrees-and-courses/undergraduate-study and
    # /study/degrees-and-courses/postgraduate-study are NOT seeded here
    # because guards.py blocks them (they are hub/navigation pages, not
    # discipline containers that list real course URLs).
    _unisq_hosts = ("www.unisq.edu.au", "unisq.edu.au")
    if parsed.netloc in _unisq_hosts:
        _unisq_base = f"{parsed.scheme}://{parsed.netloc}/study/degrees-and-courses"
        _unisq_disciplines = (
            "",  # root listing (?studentType=international added below)
            "arts-and-communication",
            "aviation",
            "business",
            "education-and-teaching",
            "engineering-and-surveying",
            "health",
            "information-technology",
            "law",
            "nursing-and-midwifery",
            "psychology-and-counselling",
            "sciences-and-agriculture",
            "uniprep",
        )
        for _disc in _unisq_disciplines:
            _path = f"{_unisq_base}/{_disc}" if _disc else _unisq_base
            _seed = f"{_path}?studentType=international"
            if _seed not in visited:
                queue.append((_seed, 0))

    # Generic: pre-seed all discovery_config.seed_urls into the BFS queue.
    # seed_urls[0] is already the start_url (first queue entry above), so we
    # skip it here to avoid double-visiting.  seed_urls[1:] are additional
    # operator-verified entry points (e.g. separate UG and PG search pages)
    # that the BFS must visit even if the crawl from seed_urls[0] wouldn't
    # naturally reach them within the page budget.
    #
    # This is the generic companion to the remaining per-host pre-seeding
    # above (UOW, Flinders, UniSQ). Any YAML with multiple seed_urls benefits
    # automatically without needing a per-host hardcoded block.
    if discovery_config is not None:
        _cfg_seeds = list(getattr(discovery_config, "seed_urls", None) or [])
        for _extra_seed in _cfg_seeds[1:]:  # skip [0] — already start_url
            if _extra_seed and _extra_seed not in visited:
                queue.append((_extra_seed, 0))
                log.info("[SEED_URL] Pre-seeded BFS queue with extra seed: %s", _extra_seed)

    if emit:
        await emit(
            "status",
            f"[DISCOVER] Crawling from {start_url} (max {max_pages} pages, "
            f"max {max_courses} candidates)",
            phase="discover",
            kind="crawl_start",
        )

    # Compile YAML allow_url_patterns once before the BFS loop so we can
    # check them cheaply against every queued URL.  These patterns act as an
    # explicit override for the hardcoded global block rules in guards.py —
    # if a URL matches a YAML allow pattern it is NEVER blocked by the global
    # list, regardless of which guard substring triggered.
    # Safety constraint: the override only fires when the URL's netloc matches
    # the start_url's netloc (prevents a rogue YAML from bypassing blocks on
    # unrelated hostnames).
    _uni_netloc = parsed.netloc  # already computed above: parsed = urlparse(start_url)
    _yaml_allow_compiled: list[tuple[str, re.Pattern]] = []  # (raw_pat, compiled)
    if discovery_config is not None:
        _ap_raw = list(getattr(discovery_config, "allow_url_patterns", None) or [])
        _ap_raw += list(getattr(discovery_config, "course_detail_url_patterns", None) or [])
        for _raw in _ap_raw:
            try:
                _yaml_allow_compiled.append((_raw, re.compile(_raw)))
            except re.error:
                log.warning("[DISCOVER] invalid allow_url_patterns regex %r — skipped", _raw)

    # block_url_patterns: compiled early so the BFS traversal loop can skip
    # matching URLs BEFORE fetching them (budget guard for Scrape.do-backed
    # discovery where each fetch costs ~6s).  The same patterns are also
    # applied post-BFS as a candidate filter (see line ~1940); compiling here
    # is cheap and prevents redundant fetches of explicitly-blocked sections
    # (e.g. ECU's /future-students/, /study/events, /degrees/study-areas/).
    _yaml_block_compiled_early: list[re.Pattern[str]] = []
    if discovery_config is not None:
        for _raw_blk in list(getattr(discovery_config, "block_url_patterns", None) or []):
            try:
                _yaml_block_compiled_early.append(re.compile(_raw_blk, re.IGNORECASE))
            except re.error:
                log.warning("[DISCOVER] invalid block_url_patterns regex %r — skipped", _raw_blk)

    # Listing-override patterns: URLs matching these bypass is_blocked_page AND
    # are treated as discovery/listing pages (crawled but NOT added to found).
    # Combines allow_blocked_listing_patterns (blocked-path override) and
    # listing_only_patterns (force-listing even for non-blocked URLs).
    _yaml_listing_compiled: list[tuple[str, re.Pattern]] = []
    if discovery_config is not None:
        for _lp_field in ("allow_blocked_listing_patterns", "listing_only_patterns"):
            for _raw in list(getattr(discovery_config, _lp_field, None) or []):
                try:
                    _yaml_listing_compiled.append((_raw, re.compile(_raw)))
                except re.error:
                    log.warning(
                        "[DISCOVER] invalid %s regex %r — skipped", _lp_field, _raw
                    )

    # force_candidate_url_patterns: category-landing-shaped URLs that the
    # operator has explicitly declared are real course detail pages.  When
    # a URL matches one of these patterns it is added directly to `found`
    # (the candidate set) rather than being pushed to the BFS drill-in
    # queue, even when _is_category_landing() returns True.  This is
    # intentionally separate from allow_url_patterns (which only governs
    # whether BFS may *visit* a URL) so that sites like Canterbury — where
    # allow_url_patterns covers intermediate navigation pages — are not
    # accidentally promoted to candidates.
    _force_candidate_compiled: list[tuple[str, re.Pattern]] = []
    if discovery_config is not None:
        for _raw in [
            *(getattr(discovery_config, "force_candidate_url_patterns", None) or []),
            *(getattr(discovery_config, "course_detail_url_patterns", None) or []),
        ]:
            try:
                _force_candidate_compiled.append((_raw, re.compile(_raw)))
            except re.error:
                log.warning(
                    "[DISCOVER] invalid force_candidate_url_patterns regex %r — skipped", _raw
                )

    # Cardiff "doesn't scrape at all" (2026-07-06): even with the longer
    # per-page timeout above, 3 sequential ~90s Scrape.do seed fetches still
    # sum to ~270s — nearly the whole discovery_phase_timeout_s budget —
    # because the BFS loop processes the queue one URL at a time. The
    # pre-seeded depth-0 URLs (start_url + any extra discovery_config.
    # seed_urls) are independent listing pages with no BFS dependency on
    # each other, so fetch them concurrently instead: wall time becomes
    # roughly the slowest single call instead of their sum, leaving the
    # rest of the budget free for actually walking the crawl. Only done
    # when Scrape.do is the fetch path (the scenario that made this
    # necessary) to keep the change scoped to the failure it fixes.
    _SEED_PREFETCH_MISS = object()
    _seed_prefetch_cache: dict[str, str | None] = {}
    # Ulster (2026-07-10): when bfs_page_budget=0 (max_pages<=0) the while-loop
    # below never runs (len(visited) < max_pages is false immediately), so any
    # seed prefetch result is discarded unread. For sites where the seed page
    # is JS-only virtual-list and yields 0 hrefs anyway (see ulster_2176.yaml),
    # this was burning ~95s of the 300s discovery_phase_timeout_s budget on a
    # Scrape.do call whose result could never be used — starving the
    # sitemap-fallback probe of retry budget it needed to survive Cloudflare's
    # flaky ROTATION_FAILED errors. Skip the prefetch entirely in that case.
    if _disc_uses_scrape_do and max_pages > 0:
        _prefetch_urls = [_u for (_u, _d) in queue if _d == 0]
        if _prefetch_urls:
            log.info(
                "[DISCOVER] scrape_do-backed discovery: prefetching %d seed "
                "URL(s) concurrently (timeout=%.0fs each) instead of "
                "sequentially",
                len(_prefetch_urls),
                _page_fetch_timeout_s,
            )
            if emit:
                await emit(
                    "status",
                    f"[DISCOVER] prefetching {len(_prefetch_urls)} seed "
                    "URL(s) concurrently via Scrape.do",
                    phase="discover",
                    kind="seed_prefetch_start",
                )

            # Limit concurrent Scrape.do render calls during seed prefetch.
            # Firing all seeds simultaneously saturates the Scrape.do account
            # and causes timeouts even for pages that succeed individually.
            # 4 concurrent render calls stays within Scrape.do's effective
            # per-account render parallelism limit; 6 was causing throttling
            # that pushed later-batch seeds past the 95s per-page timeout.
            # ceil(N/4) × ~25s/page still finishes well within the 300s
            # discovery budget for typical seed counts (e.g. 36 seeds =
            # 9 batches × 25s = 225s, leaving 75s for BFS cross-links).
            _SEED_SCRAPE_DO_CONCURRENCY = 4
            _prefetch_sem = asyncio.Semaphore(_SEED_SCRAPE_DO_CONCURRENCY)

            async def _prefetch_one(_u: str) -> tuple[str, str | None]:
                async with _prefetch_sem:
                    _timeout = min(_page_fetch_timeout_s, max(_remaining_budget_s(), 1.0))
                    try:
                        _html = await asyncio.wait_for(
                            fetch_html(_u, retries=0), timeout=_timeout
                        )
                    except asyncio.TimeoutError:
                        log.warning(
                            "[DISCOVER] seed prefetch timed out after %ss — %s",
                            _timeout,
                            _u,
                        )
                        _html = None
                return _u, _html

            _prefetch_results = await asyncio.gather(
                *(_prefetch_one(_u) for _u in _prefetch_urls)
            )
            _seed_prefetch_cache.update(dict(_prefetch_results))

    while queue and len(visited) < max_pages and len(found) < max_courses:
        url, depth = queue.pop(0)
        # Dedup on normalized URL so ?studentType=international and the bare
        # URL are treated as the same page and not fetched twice (Issue 2).
        _url_norm = _normalize_url_for_dedup(url)
        if url in visited or _url_norm in visited_normalized:
            continue
        visited.add(url)
        visited_normalized.add(_url_norm)

        # Phase A safety net (SCRAPING_ACCURACY_PLAN.md §A.3): drop URLs
        # that match the explicit page blocklist (apply / fees / news /
        # faculty / etc.) BEFORE we spend a fetch on them.  This is an
        # additional layer on top of the existing _is_known_non_course_url
        # / _JUNK_LAST_SEG_RE checks; both must say "ok" for the URL to
        # be fetched.  Cheaper than a network round-trip and surfaces a
        # clean reason in the discovery log.
        #
        # YAML allow_url_patterns override: if the URL matches any pattern
        # declared in the per-university YAML config AND is on the same
        # hostname, skip the global block check entirely.  This lets operators
        # fix unusual URL structures (e.g. Bath Spa's /student-life/…/course)
        # via YAML without a developer change to guards.py.
        # Check listing-only override FIRST — these bypass is_blocked_page AND
        # prevent the URL from being added to the course candidate set.
        _yaml_listing_override = False
        if _yaml_listing_compiled:
            _url_parsed_l = urlparse(url)
            if _url_parsed_l.netloc == _uni_netloc:
                _url_path_q = _url_parsed_l.path + (
                    "?" + _url_parsed_l.query if _url_parsed_l.query else ""
                )
                for _raw_pat_l, _compiled_pat_l in _yaml_listing_compiled:
                    if _compiled_pat_l.search(_url_path_q) or _compiled_pat_l.search(url):
                        _yaml_listing_override = True
                        log.info(
                            "[DISCOVER] YAML listing override: %s treated as listing-only page"
                            " (pattern: %r) — crawling for links, NOT adding as course candidate",
                            _url_parsed_l.path,
                            _raw_pat_l,
                        )
                        if emit:
                            await emit(
                                "status",
                                f"[DISCOVER] YAML listing override: {_url_parsed_l.path} treated"
                                f" as listing-only page (pattern: {_raw_pat_l!r})",
                                phase="discover",
                                kind="yaml_listing_override",
                            )
                        break

        _yaml_allow_override = False
        if _yaml_allow_compiled:
            _url_parsed = urlparse(url)
            if _url_parsed.netloc == _uni_netloc:
                for _raw_pat, _compiled_pat in _yaml_allow_compiled:
                    if _compiled_pat.search(url) or _compiled_pat.search(_url_parsed.path):
                        _yaml_allow_override = True
                        if emit:
                            await emit(
                                "status",
                                f"[DISCOVER] YAML allow override: {_url_parsed.path} bypassed global block (pattern: {_raw_pat!r})",
                                phase="discover",
                                kind="yaml_allow_override",
                            )
                        log.info(
                            "[DISCOVER] YAML allow override: %s bypassed global block (pattern: %r)",
                            _url_parsed.path,
                            _raw_pat,
                        )
                        break

        # Seed exemption (ACU job_edd918ab4c88, 2026-07-08): URLs enqueued at
        # depth 0 are crawl seeds — either explicitly configured in YAML
        # (seed_urls / listing pre-seeds) or selected by discovery itself as
        # the course-listing start page.  The URL classifier exists to filter
        # *crawled links*, not seeds; a global prefix rule like "/study-at-"
        # (added for UOW marketing pages) must never block a configured
        # listing seed like ACU's /study-at-acu/find-a-course/.  Crawled
        # links (depth >= 1) keep full classification.
        if depth == 0 and not _yaml_allow_override and not _yaml_listing_override:
            try:
                from app.services.scraper.guards import is_blocked_page as _ibp_seed

                _seed_blocked, _seed_reason = _ibp_seed(url, None)
            except Exception:  # noqa: BLE001
                _seed_blocked, _seed_reason = (False, "")
            if _seed_blocked:
                log.info(
                    "[DISCOVER] seed exemption: %s matched block rule %r but is a"
                    " crawl seed — fetching anyway (classification applies to"
                    " crawled links only)",
                    url,
                    _seed_reason,
                )

        if depth > 0 and not _yaml_allow_override and not _yaml_listing_override:
            try:
                from app.services.scraper.guards import is_blocked_page

                _blocked, _block_reason = is_blocked_page(url, None)
            except Exception:  # noqa: BLE001 — never let the safety net abort discovery
                _blocked, _block_reason = (False, "")
            if _blocked:
                if emit:
                    await emit(
                        "status",
                        f"[DISCOVER] blocked {_block_reason}: {url}",
                        phase="discover",
                        kind="page_blocked",
                        reason=_block_reason,
                    )
                # Bug 7: when discovery blocks a fee_page URL, pass it back to
                # the caller so it can be used as a central-fee-parser candidate
                # instead of being silently discarded.  The caller supplies an
                # empty list as `_blocked_fee_urls_sink`; we append here.
                if _block_reason == "fee_page" and _blocked_fee_urls_sink is not None:
                    _blocked_fee_urls_sink.append(url)
                continue

        # YAML block_url_patterns — traversal-level guard (depth > 0 only;
        # depth-0 seeds are always fetched regardless).  This mirrors the
        # post-BFS block_url_patterns filter but fires BEFORE the fetch so
        # that Scrape.do-backed discovery doesn't waste render budget on
        # pages the operator has explicitly excluded (e.g. ECU's
        # /future-students/, /study/events, /degrees/study-areas/).
        # allow_url_patterns takes precedence (already checked above).
        if depth > 0 and _yaml_block_compiled_early and not _yaml_allow_override:
            _bfs_blocked = any(_p.search(url) for _p in _yaml_block_compiled_early)
            if _bfs_blocked:
                if emit:
                    await emit(
                        "status",
                        f"[DISCOVER] block_url_patterns (BFS): skipping {url}",
                        phase="discover",
                        kind="bfs_block_url_pattern",
                    )
                log.info("[DISCOVER] block_url_patterns (BFS): skipping %s", url)
                continue

        # Discovery-level fetch: one shot (retries=0) so that this loop —
        # not the inner http_fetcher retry loop — controls the retry policy.
        # fetch_html(retries=2) [default] would add 3 attempts × 30s timeout
        # inside every discovery-level retry, multiplying total wait time by 9
        # for URLs that ultimately fail (9 HTTP calls instead of 3).
        #
        # Each attempt is bounded by discovery_page_fetch_timeout_s (Cardiff
        # job_82781680a1e4, 2026-07-06): the scrape_do_skip_fallbacks fast-path
        # can internally try static-then-render (up to 180s) inside a single
        # fetch_html() call, and this loop calls fetch_html() up to 3 times per
        # page — worst case 360-540s, more than the entire discovery deadline,
        # stalling the whole crawl on one unresponsive page. Timing out here
        # degrades to the existing "fetch failed" handling (skip this page,
        # move on) instead of consuming the whole budget.
        async def _bounded_fetch(_u: str) -> str | None:
            _cached = _seed_prefetch_cache.pop(_u, _SEED_PREFETCH_MISS)
            if _cached is not _SEED_PREFETCH_MISS and _cached:
                return _cached
            # A failed seed prefetch must get one real queued visit to the same
            # URL. Returning the cached None here silently skipped that retry.
            try:
                return await asyncio.wait_for(
                    fetch_html(_u, retries=0),
                    timeout=_page_fetch_timeout_s,
                )
            except asyncio.TimeoutError:
                log.warning(
                    "[DISCOVER] fetch timed out after %ss — %s",
                    _page_fetch_timeout_s,
                    _u,
                )
                return None

        html = await _bounded_fetch(url)
        # Budget guard (Cardiff job_72d3725aea12): only spend a retry if
        # enough of the discovery deadline remains to also fit the sitemap
        # fallback afterward. Without this, a handful of uniformly-timing-out
        # seed URLs can each burn a full extra attempt and starve the
        # fallback of any time at all — turning "slow" into "nothing at all
        # got scraped". When Scrape.do is in play (_page_fetch_timeout_s
        # already stretched to fit its own 90s client timeout), a same-length
        # retry after a genuine timeout is very unlikely to succeed any
        # faster — skip the discovery-level retry entirely and rely on the
        # parallel seed prefetch below instead.
        if (
            not html
            and not _disc_uses_scrape_do
            and _remaining_budget_s()
            > (_page_fetch_timeout_s + _SITEMAP_FALLBACK_MIN_BUDGET_S)
        ):
            # Brief pause then one more attempt on the same URL — handles
            # transient 5xx / rate-limit blips on category listing pages
            # (e.g. /nursing-and-midwifery) without compounding delay.
            await asyncio.sleep(1)
            html = await _bounded_fetch(url)
        elif not html:
            log.warning(
                "[DISCOVER] skipping retry for %s — only %.0fs left in discovery "
                "budget, reserving it for sitemap fallback",
                url,
                _remaining_budget_s(),
            )
        # Issue 3: if still nothing and the URL had a query string (e.g.
        # ?studentType=international), retry with the bare path once — some
        # servers reject the param but serve the page fine without it.
        _query_keys = {
            part.partition("=")[0].lower()
            for part in urlparse(url).query.split("&")
            if part
        }
        if (
            not html
            and "?" in url
            and not (_query_keys & _SEMANTIC_PAGINATION_QUERY_KEYS)
            and _remaining_budget_s()
            > (_page_fetch_timeout_s + _SITEMAP_FALLBACK_MIN_BUDGET_S)
        ):
            _bare_url = url.split("?", 1)[0]
            if _bare_url not in visited:
                await asyncio.sleep(1)
                html = await _bounded_fetch(_bare_url)
                if html:
                    log.info(
                        "[DISCOVER] fetch succeeded without query params for %s", url
                    )
        if not html:
            # A3 (fetch-layer brief): include the actual HTTP status / tier /
            # response snippet recorded by http_fetcher at its final-failure
            # point, so operators can distinguish 429 vs 403 vs timeout
            # instead of guessing from "check site connectivity".
            _err_detail = format_fetch_error(url) or "no status recorded (timeout?)"
            # Log at ERROR level so missing-category failures are visible
            # in the dashboard sweep log, not just silently skipped.
            log.error(
                "[DISCOVER] fetch failed (all retries) — %s — %s — courses in "
                "this category will be missing from this run",
                url,
                _err_detail,
            )
            if emit:
                await emit(
                    "status",
                    f"[DISCOVER] ERROR: fetch failed for {url} — {_err_detail} "
                    f"— courses in this category will be missing.",
                    phase="discover",
                    kind="page_fetch_fail",
                    error=True,
                )
            continue

        # Classify the page first. Listing pages get their links harvested
        # AND may have nav links followed; detail pages only contribute
        # themselves (no nav drill-in); unknown pages still get the legacy
        # link-extraction treatment so we don't regress on sites whose
        # template the classifier doesn't recognise.
        try:
            classification = classify_page(html, url)
        except Exception:
            classification = {"page_type": "unknown", "course_links": [], "reason": "classify failed"}
        ptype = classification.get("page_type", "unknown")

        if emit:
            await emit(
                "status",
                f"[DISCOVER] classified {url}: {ptype} ({classification.get('reason', '')})",
                phase="discover",
                kind="page_classified",
                page_type=ptype,
            )

        before = len(found)

        # ── Self-candidate for confirmed detail pages ────────────────────
        # When the classifier identifies the CURRENT page as a course
        # detail (it fetched it, parsed it, found course content), add
        # the URL itself to the candidate set immediately. Without this,
        # sites like AIT whose course URLs look like category landings
        # (/courses/2d-animation, /courses/game-design) are visited,
        # correctly classified as detail pages, but then silently dropped
        # because:
        #   (a) the detail branch returns course_links=[] (no outbound
        #       course links to harvest), AND
        #   (b) the legacy link sweep is suppressed for detail pages.
        # The fix: trust the page-content classifier over the URL-shape
        # heuristic — if we fetched it and it looks like a course, it IS
        # a course candidate, regardless of its URL depth.
        if ptype == "detail" and url not in found and not _yaml_listing_override:
            from app.services.scraper.extractors.course_name import _smart_case
            slug_name = _smart_case(url.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").replace("_", " "))
            found[url] = slug_name
            log.info("[DISCOVER] added self as candidate %s", url)
            if emit:
                await emit(
                    "status",
                    f"[DISCOVER] added self as candidate {url}",
                    phase="discover",
                    kind="self_candidate",
                )

        # Take the classifier's curated list when it found any — those
        # have already been deduped, junk-filtered, and resolved against
        # the page's origin.
        from app.services.scraper.extractors.acadia_html import CATALOGUE_URL, linked_award_cards
        if url == CATALOGUE_URL and parsed.hostname == "www2.acadiau.ca":
            for target, award in linked_award_cards(html, url).items():
                if len(found) >= max_courses:
                    break
                found.setdefault(target, award)
        for link in classification.get("course_links", []) or []:
            u = link.get("url")
            n = _PROMO_PREFIX_RE.sub("", link.get("name") or "").strip()
            if not u or u in found:
                continue
            # If the page classifier returned a 3-segment discipline/category
            # page as a "course link" (e.g. UniSQ /study/degrees-and-courses/
            # business), enqueue it for drill-in rather than adding to the
            # candidate set. Without this check these pages end up in `found`
            # and are later STAGE-rejected as category_landing_page — the BFS
            # never drills into them to harvest the real course URLs inside.
            #
            # Exception: the YAML operator can use force_candidate_url_patterns
            # to declare that URLs matching certain patterns are real course
            # detail pages even when their URL-shape looks like a category hub.
            # The canonical example is Strath where /courses/undergraduate/<slug>/
            # triggers _is_category_landing() but IS an individual degree page.
            if _is_category_landing(u):
                _u_path_only = urlparse(u).path
                if _force_candidate_compiled and any(
                    cp.search(_u_path_only) or cp.search(u)
                    for _, cp in _force_candidate_compiled
                ):
                    found[u] = n
                    if len(found) >= max_courses:
                        break
                    continue
                if depth < 2 and u not in visited:
                    queue.append((u, depth + 1))
                continue
            found[u] = n
            if len(found) >= max_courses:
                break

        # ── Detail page: still enqueue child/sibling course URLs ────────
        # Even though the current page is a detail, its nav may link to
        # sibling courses or deeper pages (e.g. AIT /courses/information-
        # technology links to /courses/information-technology/vocational-
        # diploma-of-it). Extract those links and enqueue them for BFS
        # drill-in — but only follow pages that look like courses or
        # category landings (to avoid crawling the whole nav).
        if ptype == "detail" and depth < 2 and len(found) < max_courses:
            _ext = _LinkExtractor()
            try:
                _ext.feed(html)
            except Exception:
                pass
            for _href, _text in _ext.links:
                _full = _resolve(_href, url, origin)
                if not _full or _full in visited or _full in found:
                    continue
                # Apply YAML block_url_patterns here too.  The main BFS loop
                # only applies this guard for depth>0 queue entries, but child
                # courses on detail pages are added directly to `found` —
                # bypassing the BFS traversal entirely.  Without this check,
                # URLs that match a block pattern (e.g. ECU's /study/extra/
                # article URLs or /postgraduate-*-courses stubs) can slip into
                # the candidate set even when the operator has explicitly
                # blocked them.
                if _yaml_block_compiled_early and any(
                    _p.search(_full) for _p in _yaml_block_compiled_early
                ):
                    continue
                if _looks_like_course(_full, _text):
                    # Real child course — add directly
                    if _full not in found and not _JUNK_TEXT.match(_text or ""):
                        _clean_child = _PROMO_PREFIX_RE.sub("", _text or "").strip()
                        found[_full] = _clean_child or _full.rsplit("/", 1)[-1]
                        log.info("[DISCOVER] added child course %s", _full)
                        if emit:
                            await emit(
                                "status",
                                f"[DISCOVER] added child course {_full}",
                                phase="discover",
                                kind="child_candidate",
                            )
                        if len(found) >= max_courses:
                            break
                elif _is_category_landing(_full) or _is_nav(_full):
                    # Might contain more courses — enqueue for drill-in
                    queue.append((_full, depth + 1))

        # ALWAYS run the legacy link sweep for listing/unknown pages.
        # The classifier curates COURSE links, but real catalogues are
        # spread across multiple listing pages reached via nav links —
        # if we skip this pass on a listing page that happens to surface
        # a few featured courses, the BFS never reaches the rest of the
        # catalogue. We only suppress this pass on `detail` pages: a
        # single course page's nav links would just send the crawler
        # back into the course we're already extracting from, wasting
        # the per-page budget.
        #
        # We deliberately re-run `_looks_like_course` here too so that
        # course links the classifier missed (unusual link templates,
        # text outside the 5–180-char window) still get harvested.
        if (ptype != "detail" or _yaml_listing_override) and len(found) < max_courses:
            ext = _LinkExtractor()
            try:
                ext.feed(html)
            except Exception:
                continue
            for href, text in ext.links:
                full = _resolve(href, url, origin)
                if not full or full in found:
                    continue
                # force_candidate_url_patterns short-circuit: some catalogue
                # templates (e.g. UWE's search-result cards) wrap the WHOLE
                # card — badge label + course name + "Course code: …" +
                # "Duration: …" + "Delivery: …" — inside a single <a>, so the
                # flattened anchor text is a 200-400 char blob that always
                # fails both _MAX_COURSE_NAME_LEN and the degree-qualifier
                # text match in _looks_like_course(), and the URL itself
                # (e.g. /N4NB/accounting-and-business-management) doesn't
                # match any _COURSE_URL_HINTS substring or _is_category_landing
                # shape either — so these links were silently dropped instead
                # of being queued or staged (UWE: ~100 course links/page,
                # only 6-17 slipped through by accident). When the operator
                # has declared the URL SHAPE alone is authoritative via YAML,
                # trust it outright and derive the name from the URL slug
                # (never from the noisy card text).
                if _force_candidate_compiled and any(
                    cp.search(urlparse(full).path) or cp.search(full)
                    for _, cp in _force_candidate_compiled
                ):
                    from app.services.scraper.extractors.course_name import _smart_case
                    _slug_name = _smart_case(
                        full.rstrip("/").rsplit("/", 1)[-1]
                        .replace("-", " ")
                        .replace("_", " ")
                    )
                    found[full] = _slug_name
                    if len(found) >= max_courses:
                        break
                    continue
                if _looks_like_course(full, text):
                    if not _JUNK_TEXT.match(text or ""):
                        _clean_text = _PROMO_PREFIX_RE.sub("", text or "").strip()
                        found[full] = _clean_text or full.rsplit("/", 1)[-1]
                    if len(found) >= max_courses:
                        break
                # PR-5 Bug 5: enqueue category landings (e.g. /courses/
                # design) for drill-in alongside generic nav. depth<2
                # allows the BFS to walk: catalogue root → category →
                # course-detail-list, which is how Torrens hides 152
                # courses behind 11 single-word category pages.
                #
                # Exception: YAML force_candidate_url_patterns can promote
                # a category-landing-shaped URL directly to `found` when
                # the operator has explicitly declared these URLs are
                # course detail pages.  The canonical example is Strath
                # where /courses/undergraduate/<slug>/ looks like a
                # discipline hub to _is_category_landing() (3-part path,
                # no degree qualifier in the slug) but IS an individual
                # degree page.  The link text from the listing exceeds
                # _MAX_COURSE_NAME_LEN (full article blurb), so
                # _looks_like_course() returns False and we land here.
                # Without force_candidate_url_patterns these 500+ course
                # pages end up in the BFS drill-in queue instead of the
                # candidate set.
                elif (
                    depth < 2
                    and full not in visited
                    and (_is_nav(full) or _is_category_landing(full))
                ):
                    if _is_category_landing(full) and _force_candidate_compiled and any(
                        cp.search(urlparse(full).path) or cp.search(full)
                        for _, cp in _force_candidate_compiled
                    ):
                        # Operator-declared course page: add to found directly.
                        found[full] = text or full.rsplit("/", 1)[-1]
                        if len(found) >= max_courses:
                            break
                    else:
                        queue.append((full, depth + 1))

            # ── Cross-origin Funnelback candidate extraction ─────────────────
            # When the BFS runs from a cross-domain search provider (e.g.
            # Funnelback on squiz.cloud for La Trobe), scrape.do already fetched
            # the full rendered HTML with all 50 course links per page, but every
            # Funnelback-wrapped link (search.latrobe.edu.au/s/redirect?url=...)
            # resolves to the university's own domain and fails _resolve()'s
            # origin check.  Re-scan the same ext.links looking specifically for
            # Funnelback redirects that unwrap to an extra_candidate_origin, and
            # add those directly to found (never to the BFS queue — we do not
            # need to crawl latrobe.edu.au pages here; that is the Playwright
            # browser path's job).
            if _extra_candidate_origins and len(found) < max_courses:
                for _fbe_href, _fbe_text in ext.links:
                    if len(found) >= max_courses:
                        break
                    if not _FUNNELBACK_REDIRECT_RE.search(_fbe_href):
                        continue
                    _fbe_full = urljoin(url, _fbe_href)
                    _fbe_unwrapped = _unwrap_funnelback_redirect(_fbe_full)
                    if _fbe_unwrapped == _fbe_full:
                        continue  # unwrap had no effect
                    if not any(_fbe_unwrapped.startswith(o) for o in _extra_candidate_origins):
                        continue
                    _fbe_clean = _fbe_unwrapped.split("#")[0]
                    if _fbe_clean in found:
                        continue
                    if _yaml_block_compiled_early and any(
                        _p.search(_fbe_clean) for _p in _yaml_block_compiled_early
                    ):
                        continue
                    # allow_url_patterns as a must-match filter (consistent with
                    # browser_discover_generic.py's behaviour for Playwright BFS)
                    if _yaml_allow_compiled and not any(
                        _cp.search(_fbe_clean) for _, _cp in _yaml_allow_compiled
                    ):
                        continue
                    if not _looks_like_course(_fbe_clean, _fbe_text):
                        continue
                    if _JUNK_TEXT.match(_fbe_text or ""):
                        continue
                    _clean_fbe = _PROMO_PREFIX_RE.sub("", _fbe_text or "").strip()
                    found[_fbe_clean] = _clean_fbe or _fbe_clean.rsplit("/", 1)[-1]

        added = len(found) - before
        if emit:
            await emit(
                "status",
                f"[DISCOVER] Page {len(visited)}/{max_pages}: +{added} candidates "
                f"(total {len(found)}) — {url}",
                phase="discover",
                kind="page_done",
                added=added,
                total=len(found),
            )

    # Sitemap fallback/supplement. An explicit discovery.sitemap_url is an
    # operator-declared catalogue source, so it supplements BFS even when BFS
    # crossed the generic fallback threshold. This is deliberately independent
    # of always_sitemap_supplement: requiring both flags caused healthy-looking
    # partial BFS results to silently omit sitemap-only courses.
    _skip_sitemap = bool(
        discovery_config is not None
        and getattr(discovery_config, "skip_sitemap_fallback", False)
    )
    _explicit_sm = _resolved_sitemap_url or None
    _yaml_always_sitemap = bool(
        discovery_config is not None
        and getattr(discovery_config, "always_sitemap_supplement", False)
    )
    _host_always_sitemap = parsed.netloc in _ALWAYS_SITEMAP_SUPPLEMENT_HOSTS
    _sitemap_is_supplement = bool(
        _explicit_sm or _yaml_always_sitemap or _host_always_sitemap
    )
    _should_fetch_sitemap = bool(
        origin
        and (
            len(found) < _SITEMAP_FALLBACK_THRESHOLD
            or _sitemap_is_supplement
        )
    )
    if _skip_sitemap and _should_fetch_sitemap:
        log.info(
            "[DISCOVER] skip_sitemap_fallback=True — skipping sitemap "
            "fallback/supplement for %s",
            origin,
        )
        if emit:
            await emit(
                "status",
                f"[DISCOVER] skip_sitemap_fallback=True — skipping sitemap/supplement "
                f"for {origin}; orchestrator will run Wayback CDX bulk lookup",
                phase="discover",
                kind="sitemap_skipped_config",
                crawl_total=len(found),
            )
    elif _should_fetch_sitemap and _remaining_budget_s() < 5:
        # Budget guard (Cardiff job_72d3725aea12): if the BFS crawl alone has
        # already exhausted (almost) the entire discovery deadline, don't
        # even start the sitemap fallback — it would get silently cancelled
        # mid-fetch by the outer `asyncio.wait_for` with zero diagnostic
        # output (exactly what made this failure look like a silent stall).
        # Failing fast here with a clear log is strictly better than a
        # deadline-exceeded exception with no visibility into what the last
        # attempted step even was.
        log.warning(
            "[DISCOVER] skipping sitemap fallback for %s — only %.0fs left "
            "in discovery budget (BFS crawl consumed the rest)",
            origin,
            _remaining_budget_s(),
        )
        if emit:
            await emit(
                "status",
                f"[DISCOVER] Crawl yielded only {len(found)} candidate(s) but "
                "skipping sitemap fallback — discovery budget nearly exhausted "
                f"({_remaining_budget_s():.0f}s left)",
                phase="discover",
                kind="sitemap_skipped_budget",
                crawl_total=len(found),
            )
    elif _should_fetch_sitemap:
        if emit:
            if len(found) < _SITEMAP_FALLBACK_THRESHOLD:
                await emit(
                    "status",
                    f"[DISCOVER] Crawl yielded only {len(found)} candidate(s) "
                    f"(< {_SITEMAP_FALLBACK_THRESHOLD}); trying sitemap fallback",
                    phase="discover",
                    kind="sitemap_trigger",
                    crawl_total=len(found),
                )
            else:
                await emit(
                    "status",
                    f"[DISCOVER] supplementing {len(found)} BFS candidate(s) "
                    "with configured sitemap",
                    phase="discover",
                    kind="sitemap_supplement",
                    crawl_total=len(found),
                )
        try:
            _sm_offset = int(getattr(discovery_config, "sitemap_offset", None) or 0)
            _fb_allow_pats: list[re.Pattern[str]] = []
            if discovery_config is not None:
                for _ap_str in (list(getattr(discovery_config, "allow_url_patterns", None) or [])):
                    try:
                        _fb_allow_pats.append(re.compile(_ap_str, re.IGNORECASE))
                    except re.error:
                        pass
            _loc_host_canonicalizations = []
            if discovery_config is not None:
                for _rule in (
                    getattr(discovery_config, "sitemap_loc_host_canonicalizations", None) or []
                ):
                    if hasattr(_rule, "dict"):
                        _loc_host_canonicalizations.append(_rule.dict())
                    elif isinstance(_rule, dict):
                        _loc_host_canonicalizations.append(_rule)
            # Bound the whole sitemap-fallback probe chain (robots.txt +
            # up to 4 generic index paths, each internally capped at
            # sitemap._PROBE_TIMEOUT_S=100s) to whatever's actually left of
            # the discovery deadline, so a slow/blocked sitemap host can't
            # consume time beyond the outer wait_for's own limit — it just
            # returns whatever it found so far instead of getting killed
            # with no cleanup.
            sitemap_courses = await asyncio.wait_for(
                discover_from_sitemap(
                    origin, emit=emit, sitemap_url=_explicit_sm, offset=_sm_offset,
                    allow_url_patterns=_fb_allow_pats or None,
                    loc_host_canonicalizations=_loc_host_canonicalizations or None,
                ),
                timeout=max(_remaining_budget_s(), 1.0),
            )
        except asyncio.TimeoutError:
            log.warning(
                "[DISCOVER] sitemap fallback for %s timed out (discovery "
                "budget exhausted)",
                origin,
            )
            sitemap_courses = []
        except Exception as exc:
            log.warning("sitemap fallback failed for %s: %s", origin, exc)
            sitemap_courses = []
        _sm_added = 0
        for c in sitemap_courses:
            u = c.get("url")
            n = c.get("name") or ""
            if not u or u in found:
                continue
            found[u] = n
            _sm_added += 1
            # NOTE: no max_courses cap here.  The sitemap is a pre-enumerated
            # finite list (e.g. Federation: 239 URLs).  Capping here prevents
            # the per-uni block_url_patterns filter (below, line ~1404) from
            # ever seeing URLs beyond position max_courses in the sitemap —
            # junk pages that fall after the cap are truncated before the
            # block filter runs, so they never get dropped and go on to waste
            # browser+vision budget.  The final [:max_courses] slice at the
            # very end of this function enforces the output limit AFTER the
            # block filter has had a chance to clean the full candidate set.
        if emit and _sitemap_is_supplement:
            await emit(
                "status",
                f"[DISCOVER] sitemap supplement added {_sm_added} new candidate(s) "
                f"(total now {len(found)})",
                phase="discover",
                kind="sitemap_supplement_done",
                added=_sm_added,
                total=len(found),
            )

    # ── Alternative listing path probe ───────────────────────────────────────
    # When the seed URL failed (e.g. /courses 404s) and the sitemap is
    # incomplete or absent, probe a small set of well-known alternative listing
    # paths (e.g. /our-courses/courses-grid-view) and harvest any linked
    # courses from each.  Only fires when found is below a generous threshold
    # so healthy universities with many results are unaffected.
    #
    # Skip entirely when the per-uni YAML sets an explicit `sitemap_url`
    # (handoff note, 2026-07-03 Ulster job_ec86dc5866cb re-run): an explicit
    # sitemap_url means the operator has already identified the definitive
    # course-catalogue source for this university. If the sitemap fetch
    # above still left `found` below threshold (bug, transient failure, or
    # a Cloudflare-blocked host that also blocks these generic paths),
    # guessing at 7 more unrelated listing paths on the same host is very
    # unlikely to succeed and just adds ~25s of wasted time per path.
    _ALT_PROBE_THRESHOLD = 15
    _ALT_LISTING_PATHS: tuple[str, ...] = (
        "/our-courses/courses-grid-view",
        "/our-courses",
        "/our-programs/all",
        "/our-programs",
        "/courses/all",
        "/all-courses",
        "/study/all",
    )
    _has_explicit_sitemap = bool(_resolved_sitemap_url)
    if not _skip_sitemap and len(found) < _ALT_PROBE_THRESHOLD and origin and not _has_explicit_sitemap:
        if emit:
            await emit(
                "status",
                f"[DISCOVER] probing {len(_ALT_LISTING_PATHS)} alt listing path(s) "
                f"for additional candidates…",
                phase="discover",
                kind="alt_probe_start",
                count=len(_ALT_LISTING_PATHS),
            )
        for _alt_path in _ALT_LISTING_PATHS:
            if len(found) >= max_courses:
                break
            _alt_url = f"{origin}{_alt_path}"
            if _alt_url in visited:
                continue
            if emit:
                await emit(
                    "status",
                    f"[DISCOVER] alt probe: {_alt_url}",
                    phase="discover",
                    kind="alt_probe",
                )
            # Cap each alt-probe at 20 s. With scrape_do_skip_fallbacks=True
            # the Scrape.do static + render attempts can each take 30-60 s on
            # Cloudflare-protected hosts (e.g. ACU), so 7 probes × 90 s = 630 s
            # easily exceeds the 300 s discovery deadline. We cancel early and
            # move on — these paths don't exist for most universities anyway.
            try:
                _alt_html = await asyncio.wait_for(
                    fetch_html(_alt_url, retries=0), timeout=20.0
                )
            except asyncio.TimeoutError:
                log.debug("[DISCOVER] alt probe %s timed out (>20s), skipping", _alt_url)
                continue
            if not _alt_html:
                continue
            visited.add(_alt_url)
            try:
                from bs4 import BeautifulSoup as _BS4

                _alt_soup = _BS4(_alt_html, "html.parser")
                for _a in _alt_soup.find_all("a", href=True):
                    _href = (_a.get("href") or "").strip()
                    _text = _a.get_text(" ", strip=True)[:200]
                    if not _href or _href.startswith(("#", "mailto:", "tel:", "javascript:")):
                        continue
                    _full = _resolve(_href, _alt_url, origin)
                    if not _full or _full in found:
                        continue
                    if _looks_like_course(_full, _text):
                        found[_full] = _text
                        if len(found) >= max_courses:
                            break
            except Exception as _alt_exc:
                log.warning(
                    "discovery: alt listing probe failed for %s: %s",
                    _alt_url,
                    _alt_exc,
                )

    # ── Category-filter expansion (T004) ────────────────────────────────
    # VIT-style course-list pages expose category filters (?course_categories
    # [0]=bbus, ?category=master, …). Each filter shows a different slice
    # of the catalogue, and the union covers more courses than the
    # unfiltered listing alone (24 → 30 on VIT). Only fires when the
    # listing path matches the expand-eligible regex inside
    # ``expand_course_list_with_categories``.
    if found and len(found) < max_courses and origin:
        existing_list = [{"url": u, "name": n} for u, n in found.items()]
        try:
            expanded = await expand_course_list_with_categories(
                start_url, existing_list, emit=emit
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("category expansion failed for %s: %s", start_url, exc)
            expanded = existing_list
        for c in expanded:
            u = c.get("url")
            n = c.get("name") or ""
            if not u or u in found:
                continue
            found[u] = n
            if len(found) >= max_courses:
                break

    # ── ECU: keep only /degrees/courses/<slug> URLs ──────────────────────────
    # ECU's sitemap and BFS harvest article pages, experience stories, career-
    # switch blogs, hub pages, and listing pages alongside real course pages.
    # For ECU specifically the ONLY valid individual course pages are at
    # /degrees/courses/<single-slug> (not /all, not /postgraduate, not nested).
    _ecu_hosts = frozenset({"ecu.edu.au", "www.ecu.edu.au"})
    if parsed.netloc in _ecu_hosts:
        _pre_ecu = len(found)
        _ecu_valid: dict[str, str] = {}
        for _eu, _en in found.items():
            try:
                _ep = urlparse(_eu).path.lower().rstrip("/")
                # Must be /degrees/courses/<slug> with exactly one slug segment.
                if not _ep.startswith("/degrees/courses/"):
                    continue
                _slug = _ep[len("/degrees/courses/"):]
                if not _slug or _slug in ("all", "search", "postgraduate", "undergraduate"):
                    continue
                # Reject nested paths (category hubs or further sub-pages).
                if "/" in _slug:
                    continue
                _ecu_valid[_eu] = _en
            except Exception:
                continue
        _removed_ecu = _pre_ecu - len(_ecu_valid)
        found = _ecu_valid
        if emit and _removed_ecu:
            await emit(
                "status",
                f"[DISCOVER] ECU post-filter: kept {len(found)} /degrees/courses/ URLs "
                f"(dropped {_removed_ecu} non-course candidates)",
                phase="discover",
                kind="ecu_course_filter",
                kept=len(found),
                dropped=_removed_ecu,
            )

    # ── Bond University: keep only /program/ URLs ────────────────────────────
    # Bond's sitemap includes pages under /study/, /sport/, /experience-bond-
    # for-yourself/ etc. that are never real program detail pages. The
    # _NON_COURSE_URL_PATTERNS filter above blocks the most egregious ones, but
    # the sitemap fallback can still yield marketing pages whose URLs don't
    # match any pattern (they sit two or three segments deep under /study/).
    # For Bond specifically the ONLY real course detail URLs are at /program/<slug>.
    # Apply a strict host-level post-filter so all remaining non-program URLs
    # are dropped here — keeping the extraction phase focused on the ~100
    # real program pages Bond publishes.
    _bond_hosts = frozenset({"bond.edu.au", "www.bond.edu.au"})
    if parsed.netloc in _bond_hosts:
        _pre_filter_count = len(found)
        found = {
            u: n for u, n in found.items()
            if urlparse(u).path.lower().startswith("/program/")
        }
        _removed = _pre_filter_count - len(found)
        if emit:
            await emit(
                "status",
                f"[DISCOVER] Bond post-filter: kept {len(found)} /program/ URLs "
                f"(dropped {_removed} non-program candidates)",
                phase="discover",
                kind="bond_program_filter",
                kept=len(found),
                dropped=_removed,
            )

    # ── CDU: drop category pages and failing redirect URLs ───────────────────
    # CDU's BFS finds two classes of non-course pages that must be removed:
    #   (a) Study-area overviews at /study/<single-word>
    #       (e.g. /study/accounting, /study/arts, /study/business).
    #       These pages have a JS-rendered course list so BFS sees only
    #       marketing copy and classifies them as "detail".
    #   (b) /study/redirect/<slug> URLs that CDU uses to deep-link from its
    #       marketing site to the handbook.  Both HTTP and Playwright fail
    #       to fetch these (auth/cookie redirect loop).  The sitemap
    #       supplement added above provides the real course URLs instead.
    # Both are safe to drop globally (no other university uses these
    # URL shapes for actual course detail pages).
    _cdu_hosts = frozenset({"cdu.edu.au", "www.cdu.edu.au"})
    if parsed.netloc in _cdu_hosts:
        _pre_cdu = len(found)
        _cdu_valid: dict[str, str] = {}
        for _cu, _cn in found.items():
            try:
                _cp = urlparse(_cu).path.lower().rstrip("/")
                # Drop /study/redirect/* — always fails to fetch
                if "/study/redirect" in _cp:
                    continue
                # Drop flat /study/<one-word> category hubs.
                # Valid course pages are either at /study/{area}/{course-slug}
                # (two+ segments after /study/) or at a non-/study/ path.
                _segments_after_study = None
                if _cp.startswith("/study/"):
                    _tail = _cp[len("/study/"):]
                    _segments_after_study = [s for s in _tail.split("/") if s]
                if _segments_after_study is not None and len(_segments_after_study) < 2:
                    # One segment = category hub (e.g. /study/accounting)
                    continue
            except Exception:
                pass
            _cdu_valid[_cu] = _cn
        _removed_cdu = _pre_cdu - len(_cdu_valid)
        found = _cdu_valid
        if emit and _removed_cdu:
            await emit(
                "status",
                f"[DISCOVER] CDU post-filter: kept {len(found)} real-course URL(s) "
                f"(dropped {_removed_cdu} category pages / redirect URLs)",
                phase="discover",
                kind="cdu_course_filter",
                kept=len(found),
                dropped=_removed_cdu,
            )

    # ── Per-uni block_url_patterns (opt-in via YAML) ────────────────────────
    # discovery.block_url_patterns is a list of regexes. Any candidate whose
    # URL matches at least one pattern is dropped here, AFTER the BFS +
    # sitemap + subdomain probes have all run. This is a single chokepoint
    # so per-uni YAML can suppress info / pathway / general pages that the
    # generic page-type classifier accepts as "course-like" but the
    # university actually publishes outside the course catalogue (e.g.
    # Federation's /study/intakes/, /study/information/, /study/skills).
    #
    # Empty list (default) = no-op. Per-uni opt-in only. Matches are case
    # insensitive against the full URL.
    _block_patterns_raw: list[str] = (
        list(discovery_config.block_url_patterns)
        if discovery_config is not None and getattr(discovery_config, "block_url_patterns", None)
        else []
    )
    _compiled_block: list[re.Pattern[str]] = []
    for _pat_str in _block_patterns_raw:
        try:
            _compiled_block.append(re.compile(_pat_str, re.IGNORECASE))
        except re.error:
            log.warning("discovery.block_url_patterns: invalid regex skipped: %s", _pat_str)
    if _compiled_block:
        _pre_block = len(found)
        found = {
            _u: _n
            for _u, _n in found.items()
            if not any(_p.search(_u) for _p in _compiled_block)
        }
        _dropped = _pre_block - len(found)
        if emit and _dropped:
            await emit(
                "status",
                f"[DISCOVER] block_url_patterns: dropped {_dropped} URL(s) "
                f"matching {len(_compiled_block)} per-uni pattern(s)",
                phase="discover",
                kind="block_url_filter",
                dropped=_dropped,
                kept=len(found),
            )

    # ── Tier 2: per-uni subdomain probes ────────────────────────────────────
    # When BFS + sitemap + alt-listing-paths all return fewer than 5 candidates
    # the university may host its course catalogue on a separate subdomain
    # (e.g. handbook.myuni.edu.au, courses.myuni.edu.au).  The per-uni YAML
    # config may declare these via DiscoveryConfig.fallback_subdomains as
    # patterns like "handbook.{domain}" or literal hostnames.
    #
    # Only fires when:
    #   - discovery_config is provided and has fallback_subdomains entries
    #   - current candidate count is below _SUBDOMAIN_PROBE_THRESHOLD
    _SUBDOMAIN_PROBE_THRESHOLD = 5
    _fallback_subdomains: list[str] = (
        discovery_config.fallback_subdomains
        if discovery_config is not None
        and hasattr(discovery_config, "fallback_subdomains")
        and discovery_config.fallback_subdomains
        else []
    )
    if len(found) < _SUBDOMAIN_PROBE_THRESHOLD and _fallback_subdomains and origin:
        # Derive the "base" domain — strip leading www. so that
        # "handbook.{domain}" expands to "handbook.myuni.edu.au" not
        # "handbook.www.myuni.edu.au".
        _parsed_origin = urlparse(origin)
        _netloc = _parsed_origin.netloc.lower()
        _apex = _netloc.removeprefix("www.")
        _scheme = _parsed_origin.scheme or "https"
        if emit:
            await emit(
                "status",
                f"[DISCOVER] only {len(found)} candidate(s) — probing "
                f"{len(_fallback_subdomains)} configured fallback subdomain(s)…",
                phase="discover",
                kind="subdomain_probe",
            )
        for _sd_pattern in _fallback_subdomains:
            if len(found) >= max_courses:
                break
            try:
                _sd_host = _sd_pattern.format(domain=_apex)
            except (KeyError, ValueError):
                _sd_host = _sd_pattern  # literal hostname, no placeholder
            _sd_origin = f"{_scheme}://{_sd_host}"
            _sd_url = _sd_origin + "/"
            if _sd_url in visited:
                continue
            log.info("discovery: Tier-2 subdomain probe → %s", _sd_url)
            if emit:
                await emit(
                    "status",
                    f"[DISCOVER] Tier-2 subdomain probe: {_sd_url}",
                    phase="discover",
                    kind="subdomain_probe",
                )
            _sd_html = await fetch_html(_sd_url, retries=1)
            if not _sd_html:
                log.debug("discovery: Tier-2 subdomain %s — no response", _sd_host)
                continue
            visited.add(_sd_url)
            try:
                from bs4 import BeautifulSoup as _BS4_sd

                _sd_soup = _BS4_sd(_sd_html, "html.parser")
                _sd_added = 0
                for _a in _sd_soup.find_all("a", href=True):
                    _href = (_a.get("href") or "").strip()
                    _text = _a.get_text(" ", strip=True)[:200]
                    if not _href or _href.startswith(("#", "mailto:", "tel:", "javascript:")):
                        continue
                    _full = _resolve(_href, _sd_url, _sd_origin)
                    if not _full or _full in found:
                        continue
                    if _looks_like_course(_full, _text):
                        found[_full] = _text
                        _sd_added += 1
                        if len(found) >= max_courses:
                            break
                if _sd_added and emit:
                    await emit(
                        "status",
                        f"[DISCOVER] Tier-2 subdomain {_sd_host}: +{_sd_added} course link(s)",
                        phase="discover",
                        kind="subdomain_probe",
                    )
                log.info(
                    "discovery: Tier-2 subdomain %s → %d new course link(s)",
                    _sd_host, _sd_added,
                )
            except Exception as _sd_exc:
                log.warning(
                    "discovery: Tier-2 subdomain probe failed for %s: %s",
                    _sd_host, _sd_exc,
                )

    # ── Per-uni discovery.must_contain (opt-in via YAML) ────────────────────
    # Substring whitelist (case-insensitive) applied AFTER block_url_patterns.
    # When non-empty, a candidate URL is kept only if it contains at least one
    # of the listed substrings. Simpler than allow_url_patterns for the common
    # case where the operator just wants "/courses/" or "/study/" in the path.
    # Empty list (default) = no-op.
    _must_contain_raw: list[str] = (
        list(discovery_config.must_contain)
        if discovery_config is not None and getattr(discovery_config, "must_contain", None)
        else []
    )
    _must_contain = [s.strip().lower() for s in _must_contain_raw if s and s.strip()]
    if _must_contain:
        _pre = len(found)
        found = {
            _u: _n
            for _u, _n in found.items()
            if any(_sub in _u.lower() for _sub in _must_contain)
        }
        _dropped_mc = _pre - len(found)
        if emit and _dropped_mc:
            await emit(
                "status",
                f"[DISCOVER] must_contain: dropped {_dropped_mc} URL(s) "
                f"missing all of {_must_contain}",
                phase="discover",
                kind="must_contain_filter",
                dropped=_dropped_mc,
                kept=len(found),
            )

    if urlparse(origin).hostname in {"www.plymouth.ac.uk", "plymouth.ac.uk"}:
        found = await _repair_plymouth_course_routes(found)
    raw = [{"url": u, "name": n} for u, n in list(found.items())[:max_courses]]
    return _dedup_year_variants(raw)


_ARCHIVED_YEAR_SLUG_RE = re.compile(r"^(?P<base>.+)-(?P<year>20\d{2})/?$")


def filter_archived_year_slugs(
    links: list[dict],
    *,
    current_year: int | None = None,
) -> tuple[list[dict], list[dict]]:
    """Prefer current canonical course pages over archived year-suffixed slugs.

    A link whose final path segment ends in ``-20XX`` (for example
    ``/courses/pgce-secondary-2023`` or ``/courses/mba-...-2021``) is excluded
    with reason ``archived_year_slug`` when:
      1. Its un-suffixed canonical path (or a newer year-suffixed version) is
         already present in ``links``, OR
    A year alone never proves a course is archived: current catalogues may
    retain old CMS slugs. Unmatched year-suffixed links remain eligible.

    Returns ``(kept_links, excluded_entries)`` where each excluded entry carries
    ``url``, ``name``, and ``reason="archived_year_slug"``.
    """
    from datetime import datetime as _dt, timezone as _tz

    ref_year = current_year if current_year is not None else _dt.now(_tz.utc).year

    canonical_paths: set[str] = set()
    newest_year_by_base: dict[str, int] = {}

    def _norm_path(url: str) -> str:
        p = urlparse(url)
        return f"{p.scheme}://{p.netloc}{p.path.rstrip('/')}".lower()

    for link in links:
        norm = _norm_path(str(link.get("url") or ""))
        m = _ARCHIVED_YEAR_SLUG_RE.match(norm)
        if m:
            base = m.group("base")
            yr = int(m.group("year"))
            if yr > newest_year_by_base.get(base, 0):
                newest_year_by_base[base] = yr
        else:
            canonical_paths.add(norm)

    kept: list[dict] = []
    excluded: list[dict] = []
    for link in links:
        url = str(link.get("url") or "")
        norm = _norm_path(url)
        m = _ARCHIVED_YEAR_SLUG_RE.match(norm)
        if m:
            base = m.group("base")
            yr = int(m.group("year"))
            has_canonical = base in canonical_paths
            has_newer_year = newest_year_by_base.get(base, 0) > yr
            if has_canonical or has_newer_year:
                excluded.append({
                    "url": url,
                    "name": link.get("name") or "",
                    "reason": "archived_year_slug",
                    "archived_year": yr,
                    "canonical_present": has_canonical,
                })
                continue
        kept.append(link)
    return kept, excluded
