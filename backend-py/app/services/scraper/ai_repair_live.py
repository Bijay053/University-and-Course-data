"""Bounded, read-only live evidence for autonomous configuration repair.

No archive, generated code, AI extraction, or course-row writes. Direct requests
use the existing public-URL policy and refuse redirects. Explicitly configured
Scrape.do transports retain the existing provider/account safety controls.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, asdict
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx

from app.services.scraper.config.context import current_uni_config
from app.services.scraper.auto_repair_candidates import is_intentionally_excluded_course_url
from app.services.scraper.guards import (
    OBVIOUS_NON_DEGREE,
    _sanitized_visible_document,
    classify_static_course_page,
    is_blocked_page,
    is_generic_course_category_name,
)
from app.services.scraper.page_type import classify_page


_MAX_PROBE_HTML_BYTES = 1_000_000
_MAX_SITEMAP_BYTES = 8_000_000
_MAX_SITEMAP_LOCATIONS = 50_000


def _incomplete_course_template(html: str) -> bool:
    """Recognize visible CMS failures, not hidden scripts or incidental prose."""
    soup = _sanitized_visible_document(html)
    region = soup.select_one("main, [role=main], article")
    if region is None:
        return False
    errors = {
        match.group(1).lower()
        for node in region.select("output, [role=alert], .alert-danger")
        for match in re.finditer(
            r'Failed to render\s+["\']([^"\']+)["\']', node.get_text(" ", strip=True), re.I,
        )
    }
    return len(errors) >= 2 and (
        region.find("h1") is None
        or any(re.search(r"(?:hero|fees?|requirements?|details|facts)", value) for value in errors)
    )


def _needs_rendered_evidence(html: str) -> bool:
    return _is_javascript_disabled_shell(html) or _incomplete_course_template(html)


def _is_javascript_disabled_shell(html: str) -> bool:
    """Detect a short JS-only placeholder without matching real course pages."""
    if not html or len(html) > 20_000:
        return False
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one("main, article, [role=main]"):
        return False
    visible = soup.get_text(" ", strip=True)
    return bool(
        re.search(r"\bjavascript is disabled\b", visible, re.I)
        and len(visible) < 1_000
    )


async def _render_direct_shell(url: str, timeout: float) -> str | None:
    """Use the existing browser pool for a direct-request JavaScript shell."""
    if timeout <= 0:
        return None
    from app.services.scraper.recovery.extractor import _browser_fetch_html

    try:
        return await asyncio.wait_for(
            _browser_fetch_html(url, timeout_ms=max(1, int(timeout * 1_000))),
            timeout=timeout,
        )
    except (asyncio.TimeoutError, asyncio.CancelledError):
        return None


def bounded_limit(limits: dict, key: str, maximum: int) -> int:
    try:
        return max(1, min(maximum, int(limits.get(key, maximum))))
    except (ValueError, TypeError, OverflowError):
        return maximum


def _bounded_html(html: str, maximum: int = _MAX_PROBE_HTML_BYTES) -> str:
    """Keep live evidence bounded without rejecting valid chrome-heavy pages."""
    encoded = html.encode("utf-8")
    if len(encoded) <= maximum:
        return html
    return encoded[:maximum].decode("utf-8", errors="ignore")


def _bounded_source(url: str, html: str) -> tuple[str, str, str]:
    from app.services.scraper.repair_source_urls import is_catalogue_source
    if re.match(r"\s*(?:<\?xml\b|<(?:urlset|sitemapindex)\b)", html):
        return _bounded_html(html, _MAX_SITEMAP_BYTES), "", ""
    if is_catalogue_source(url) and len(html.encode("utf-8")) >= _MAX_PROBE_HTML_BYTES:
        return "", "unsupported_content", "Catalogue exceeds bounded evidence size; coverage is incomplete"
    return _bounded_html(html), "", ""


def official_url(url: str, seed: str, extra_hosts=()) -> bool:
    """Exact university host (and its www alias), never arbitrary suffixes."""
    try:
        target, origin = urlsplit(url), urlsplit(seed)
        return (
            target.scheme in ("http", "https")
            and not target.username and not target.password
            and target.port in (None, 80, 443)
            and bool(target.hostname)
            and target.hostname.lower().removeprefix("www.") in {
                (origin.hostname or "").lower().removeprefix("www."),
                *(str(host).lower().removeprefix("www.") for host in extra_hosts),
            }
        )
    except ValueError:
        return False


async def _fetch_official(url: str, config, timeout: float) -> tuple[str, str, str]:
    """Reuse the config-generator SSRF policy without unsafe redirect/fallbacks."""
    from app.services.scraper_config_ai import _is_safe_public_url

    safe, reason = await asyncio.to_thread(_is_safe_public_url, url)
    if not safe:
        return "", "network_failure" if "DNS" in reason else "unsafe_url", reason
    discovery, extraction = config.discovery, config.extraction
    render = bool(getattr(extraction, "scrape_do_render", False)
                  or getattr(discovery, "scrape_do_render", False)
                  or urlsplit(url).hostname in (
                      getattr(extraction, "scrape_do_render_hostnames", ()) or ()
                  ))
    proxy = render or bool(getattr(extraction, "scrape_do_static", False)
                           or getattr(extraction, "scrape_do_static_on_failure", False)
                           or getattr(discovery, "scrape_do_skip_fallbacks", False))
    if proxy:
        from app.services.scraper.http_fetcher import fetch_html_scrape_do, get_last_fetch_failure
        fetch_started = time.monotonic()
        html = await fetch_html_scrape_do(
            url, render=render, max_retries=0, request_timeout_seconds=timeout,
            super_mode=bool(getattr(discovery, "scrape_do_super", False)),
            geo_code=getattr(extraction, "scrape_do_geo", None) or None,
        )
        if html:
            if _needs_rendered_evidence(html):
                template_failed = _incomplete_course_template(html)
                if not render:
                    remaining = timeout - (time.monotonic() - fetch_started)
                    if remaining > 0:
                        rendered = await fetch_html_scrape_do(
                            url,
                            render=True,
                            max_retries=0,
                            request_timeout_seconds=remaining,
                            super_mode=bool(getattr(discovery, "scrape_do_super", False)),
                            geo_code=getattr(extraction, "scrape_do_geo", None) or None,
                        )
                        if rendered and not _needs_rendered_evidence(rendered):
                            return _bounded_source(url, rendered)
                if template_failed:
                    return "", "source_render_failure", "Official page components failed to render; fresh course evidence unavailable"
                return "", "challenge", "JavaScript-disabled shell; live course HTML unavailable"
            return _bounded_source(url, html)
        failure = get_last_fetch_failure() or {}
        kind = failure.get("kind")
        classification = ("challenge" if kind == "challenge_page" else
                          "not_published" if kind == "origin_not_found" else "network_failure")
        return "", classification, f"Configured provider did not return live HTML ({kind or 'unavailable'})"
    # Unlike fetch_html(), this cannot fall through to Wayback, a paid provider,
    # or several retries. Every request consumes exactly one page-budget slot.
    insecure = set(getattr(config.discovery, "insecure_tls_direct_hostnames", []) or [])
    fetch_started = time.monotonic()
    from app.services.scrape_assistant_tools import PublicNetworkBackend
    transport = httpx.AsyncHTTPTransport(verify=(urlsplit(url).hostname not in insecure), retries=0)
    transport._pool._network_backend = PublicNetworkBackend()
    path = urlsplit(url).path
    # Policy and sitemap requests are not HTML requests. A server may correctly
    # reject the HTML-only Accept header with 406 before returning robots.txt.
    accept = ("text/plain" if path == "/robots.txt" else
              "application/xml,text/xml;q=0.9" if path.lower().endswith(".xml") else
              "text/html,application/xhtml+xml")
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=False,
        transport=transport, trust_env=False,
        verify=(urlsplit(url).hostname not in insecure),
        headers={"User-Agent": "StudyInfoCentre-SourceVerifier/1.0", "Accept": accept},
    ) as client:
        async with client.stream("GET", url) as response:
            if response.status_code in (404, 410):
                return "", "not_published", f"HTTP {response.status_code}"
            if response.status_code in (401, 403, 429):
                remaining = max(5.0, timeout - (time.monotonic() - fetch_started))
                rendered = await _render_direct_shell(url, remaining)
                if rendered and not _needs_rendered_evidence(rendered):
                    return _bounded_source(url, rendered)
                import os
                if os.environ.get("SCRAPE_DO_TOKEN"):
                    from app.services.scraper.http_fetcher import fetch_html_scrape_do
                    rem2 = max(5.0, timeout - (time.monotonic() - fetch_started))
                    proxied = await fetch_html_scrape_do(
                        url,
                        render=True,
                        max_retries=0,
                        request_timeout_seconds=rem2,
                        super_mode=bool(getattr(discovery, "scrape_do_super", False)),
                        geo_code=getattr(extraction, "scrape_do_geo", None) or None,
                    )
                    if proxied and not _needs_rendered_evidence(proxied):
                        return _bounded_source(url, proxied)
                return "", "challenge", f"HTTP {response.status_code}; access not verified"
            if response.is_redirect:
                canonical = canonical_slash_redirect(url, response.headers.get("location", ""))
                if not canonical:
                    canonical = official_course_redirect(url, response.headers.get("location", ""))
                if canonical:
                    # Return the publisher's Location; never guess or rewrite
                    # a course URL. The caller must verify policy before GET.
                    return "", "canonical_redirect", canonical
                return "", "network_failure", "Redirect refused; destination not verified"
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").lower()
            is_robots = urlsplit(url).path == "/robots.txt" and "text/plain" in content_type
            if "html" not in content_type and "xml" not in content_type and not is_robots:
                return "", "unsupported_content", "Live HTML evidence required"
            # XML catalogues have a separate bounded budget. Treating their
            # HTML-sized prefix as a complete catalogue would be unsafe;
            # course HTML retains the original, smaller limit.
            byte_limit = _MAX_SITEMAP_BYTES if "xml" in content_type else _MAX_PROBE_HTML_BYTES
            chunks, size = [], 0
            async for chunk in response.aiter_bytes():
                remaining = byte_limit - size
                if remaining <= 0:
                    break
                chunks.append(chunk[:remaining])
                size += min(len(chunk), remaining)
                if len(chunk) > remaining:
                    break
            html = b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
            from app.services.scraper.repair_source_urls import is_catalogue_source
            if size >= byte_limit and is_catalogue_source(url):
                return "", "unsupported_content", "Catalogue exceeds bounded evidence size; coverage is incomplete"
            if is_robots:
                return html, "", ""
            if "xml" in content_type:
                # Complete locations in a bounded prefix can seed independent
                # page checks. They never establish full catalogue coverage.
                return html, "", ""
            if _needs_rendered_evidence(html):
                template_failed = _incomplete_course_template(html)
                remaining = timeout - (time.monotonic() - fetch_started)
                rendered = await _render_direct_shell(url, remaining)
                if rendered and not _needs_rendered_evidence(rendered):
                    return _bounded_source(url, rendered)
                if template_failed:
                    return "", "source_render_failure", "Official page components failed to render; browser could not obtain complete course evidence"
                return "", "challenge", "JavaScript-disabled shell; browser rendering unavailable"
            return html, "", ""


_LABEL = re.compile(
    r"\b(qualification|credential|award|degree|duration|course length|length|study mode|mode of study|campus|location|"
    r"intake|start date|international (?:tuition|fee)|tuition fee|ielts|entry requirements?)\b", re.I
)
_AWARD = re.compile(
    r"\b(bachelor|master|doctor|phd|bsc|ba|beng|msc|ma|meng|mba|llb|llm|diploma|certificate)\b",
    re.I,
)
_FAILURES = {"network_failure", "challenge", "unsafe_url", "budget_exhausted", "unsupported_content", "source_render_failure"}
_REJECTED = {"listing", "non_course", "non_degree", "ineligible", "not_published"}
_RELATED_COURSE_SELECTOR = (
    ".related-courses, .related, .course-list, .course-card, .partners, "
    "[class*=related-course], [class*=course-card]"
)
_NON_COURSE_CATALOGUE_ROUTE = re.compile(
    r"(?:^|[-/])(?:clearing|fees?|funding|apply|admissions?|open-days?|"
    r"student-life|accommodation|how-to-apply|short-courses?|"
    r"professional-development)(?:$|[-/])",
    re.I,
)


def _course_detail_families(text: str) -> set[str]:
    """Return distinct labelled detail families, not generic page keywords."""
    patterns = {
        "award": r"\b(?:qualification|award|degree)\b",
        "duration": r"\b(?:duration|course length)\b",
        "mode": r"\b(?:study mode|mode of study)\b",
        "location": r"\b(?:campus|location)\b",
        "intake": r"\b(?:intake|start date)\b",
        "fees": r"\b(?:international tuition|tuition fee|international fee)\b",
        "entry": r"\bentry requirements?\b",
        "english": r"\bIELTS\b",
    }
    return {name for name, pattern in patterns.items() if re.search(pattern, text, re.I)}


def _fallback_course_region(soup):
    """Find a title-owning content wrapper when a page has no semantic main.

    Some official templates (including ARU) place the H1 in a hero div and
    course details in sibling content divs. Climb only from that H1 and require
    multiple labelled detail families in the candidate wrapper. Related cards
    are removed from a copy while scoring, so their metadata cannot establish
    ownership or contaminate the chosen region.
    """
    from bs4 import BeautifulSoup

    title = soup.find("h1")
    if title is None:
        return None
    for ancestor in title.parents:
        if ancestor.name in ("body", "html", "[document]"):
            break
        if ancestor.name not in ("div", "section"):
            continue
        probe = BeautifulSoup(str(ancestor), "html.parser")
        for node in probe.select(_RELATED_COURSE_SELECTOR):
            node.decompose()
        if len(_course_detail_families(probe.get_text(" ", strip=True))) >= 2:
            return ancestor
    return None


def _course_links_in_region(region, url: str, extra_hosts=()) -> list[dict]:
    """Supplement title-keyword discovery for conventional degree detail paths."""
    links = []
    seen = set()
    for anchor in region.select("a[href]"):
        href = anchor.get("href", "").strip()
        text = anchor.get_text(" ", strip=True)
        candidate = urldefrag(urljoin(url, href))[0]
        if re.search(r"/s/(?:redirect|search)", urlsplit(candidate).path, re.I):
            # Decode university-published search-result links locally. Never
            # request the tracking endpoint or inherit its host as authority.
            from app.services.scraper.discovery import _unwrap_funnelback_redirect
            candidate = urldefrag(_unwrap_funnelback_redirect(candidate))[0]
        path = urlsplit(candidate).path
        if (
            len(text) < 5 or not official_url(candidate, url, extra_hosts)
            or not re.fullmatch(
                r"(?:/study/(?:undergraduate|postgraduate)/[^/]+|/courses/(?:[^/]+/)*[^/]+)/?",
                path, re.I,
            )
        ):
            continue
        if (
            re.search(r"/(?:course-search|courses?|subjects?|index)/?$", path, re.I)
            or re.search(r"/courses/(?:ug|pg|cpd|undergraduate|postgraduate)/?$", path, re.I)
            or _NON_COURSE_CATALOGUE_ROUTE.search(path)
            or _NON_COURSE_CATALOGUE_ROUTE.search(text)
        ):
            continue
        if candidate not in seen:
            seen.add(candidate)
            links.append({"url": candidate, "name": text})
    return links


@dataclass(frozen=True)
class AudienceOptionEvidence:
    """Typed evidence for one audience selector option.

    ``container`` is deliberately retained: values extracted from a selector
    are only authoritative for the panel that owns that selector.  Callers
    must not flatten these records into page-wide text.
    """

    audience: str
    label: str
    value: str
    container: str
    source_url: str | None = None
    source_official: bool = False
    intake_months: tuple[int, ...] = ()
    intake_year: int | None = None


_AUDIENCE_RE = re.compile(r"\b(international|overseas|domestic|home|uk)\b", re.I)
_AUDIENCE_OPTION_LABEL = re.compile(
    r"^\s*(?:international|overseas|domestic|home|uk)"
    r"(?:\s+and\s+EU)?\s+(?:students?|applicants?|fee\s*payers?|fees?|tuition)\b"
    r"|^\s*(?:international|overseas|domestic|home|uk)\s*$",
    re.I,
)
_MONTH_NUM = {m.lower(): i for i, m in enumerate(
    ("January", "February", "March", "April", "May", "June",
     "July", "August", "September", "October", "November", "December"), 1
)}


def extract_audience_option_evidence(
    html: str, page_url: str, seed_url: str, extra_hosts=()
) -> dict:
    """Extract typed selector evidence, preserving panel ownership.

    This intentionally does not search arbitrary page text.  A selector is
    usable only when every relevant option has one unambiguous audience
    identity.  Linked sources must remain on the configured official host.
    Image-only selectors and conflicting labels return ``needs_review``.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    selectors = soup.select("select, [role='listbox']")
    records: list[AudienceOptionEvidence] = []
    issues: list[str] = []
    for index, selector in enumerate(selectors):
        options = selector.select("option, [role='option']")
        # CSS-background custom controls have no trustworthy textual option
        # identity; record them for review instead of borrowing page text.
        if not options and (
            selector.get("style") and "background" in selector.get("style", "").lower()
            or any("audience" in str(cls).lower() for cls in selector.get("class", []))
        ):
            issues.append("custom image/CSS-background audience control needs review")
        relevant = []
        for option in options:
            group = option.find_parent("optgroup")
            explicit_label = " ".join(filter(None, [
                str(option.get("data-audience") or ""),
                str(option.get("data-fee-type") or ""),
                str(option.get("aria-label") or ""),
                str(option.get("title") or ""),
                " ".join(img.get("alt", "") for img in option.select("img")),
                str(group.get("label") if group else ""),
            ])).strip()
            text = option.get_text(" ", strip=True)
            label = " ".join(filter(None, [explicit_label, text]))
            # Course-picker options such as "International Relations MA" are
            # course names, not audience choices. Only explicit metadata or
            # audience-labelled visible options establish selector identity.
            identity_text = explicit_label or (text if _AUDIENCE_OPTION_LABEL.search(text) else "")
            matches = {m.casefold() for m in _AUDIENCE_RE.findall(identity_text)}
            if not matches:
                continue
            identities = {
                "international" if m in {"international", "overseas"} else "domestic"
                for m in matches
            }
            if len(identities) > 1:
                issues.append("conflicting audience labels in one selector")
                continue
            audience = next(iter(identities))
            # An image-only option has no textual identity and cannot be used.
            image_identity = bool(option.select("img")) and not text
            if image_identity or not text:
                issues.append("image-only audience option")
                continue
            source = option.get("data-source") or option.get("data-url") or option.get("href")
            source_url = urljoin(page_url, source) if source else None
            official = bool(source_url and official_url(source_url, seed_url, extra_hosts))
            if source_url and not official:
                issues.append("linked audience source is not official")
                continue
            months = tuple(sorted({
                number for name, number in _MONTH_NUM.items()
                if re.search(rf"\b{name}\b", text, re.I)
            }))
            year_match = re.search(r"\b20\d{2}\b", text)
            # Keep a real DOM identity.  nth-of-type is not stable for
            # custom listboxes (and can point at a sibling element after a
            # render); id/name/data-panel are stable ownership anchors.
            selector_id = (
                selector.get("id")
                or selector.get("name")
                or selector.get("data-panel")
                or selector.get("aria-controls")
                or f"audience-selector-{index}"
            )
            option_id = (
                option.get("value")
                or option.get("id")
                or option.get("data-value")
                or label
            )
            relevant.append(AudienceOptionEvidence(
                audience=audience, label=label, value=str(option_id),
                container=str(selector_id),
                source_url=source_url, source_official=official,
                intake_months=months,
                intake_year=int(year_match.group()) if year_match else None,
            ))
        records.extend(relevant)
    audiences = {r.audience for r in records}
    if issues:
        status = "needs_review"
    elif not records:
        status = "unconfirmed"
    elif len(audiences) > 1:
        status = "accepted"
    else:
        status = "accepted"
    return {
        "status": status,
        "evidence": [asdict(record) for record in records],
        "issues": issues,
        "same_panel": len({r.container for r in records}) <= 1,
        "linked_official": all(r.source_official or not r.source_url for r in records),
    }


def audience_scoped_recipe_proposals(evidence: dict) -> dict:
    """Build typed intake/English proposals only from linked selector evidence."""
    # Callers may provide all independently fetched page evidence under
    # ``course_evidence``. A single first-page proposal is never a safe
    # university-wide recipe.
    course_evidence = evidence.get("course_evidence")
    if course_evidence:
        if any(
            str(row.get("container") or "").startswith("audience-selector-")
            for item in course_evidence
            for row in item.get("evidence", [])
            if isinstance(row, dict)
        ):
            return {"status": "needs_review", "proposals": [], "reason": "unstable positional selector identity"}
        proposals = [
            audience_scoped_recipe_proposals(item).get("proposals", [])
            for item in course_evidence
        ]
        flat = [rows[0] for rows in proposals if rows]
        if len(flat) != len(course_evidence):
            return {"status": "needs_review", "proposals": [], "reason": "course audience evidence unresolved"}
        def signature(item):
            if any(
                str(r.get("container") or "").startswith("audience-selector-")
                for r in item.get("selectors", [])
            ):
                return None
            return (
                tuple(sorted((r.get("container"), r.get("option"), r.get("audience"),
                              tuple(r.get("intake_months") or ()), r.get("intake_year"),
                              r.get("source_url")) for r in item.get("selectors", []))),
                tuple(item.get("intake_months") or ()),
                tuple(item.get("source_urls") or ()),
                (item.get("english") or {}).get("central_page"),
            )
        if len({signature(item) for item in flat}) != 1:
            return {"status": "needs_review", "proposals": [], "reason": "conflicting course audience proposals"}
        return {"status": "accepted", "proposals": [flat[0]]}
    if evidence.get("status") != "accepted" or evidence.get("issues"):
        return {"status": "needs_review", "proposals": [], "reason": "audience evidence is unresolved"}
    rows = [r for r in evidence.get("evidence", []) if r.get("audience") == "international"]
    if not rows or not evidence.get("same_panel") or not evidence.get("linked_official"):
        return {"status": "needs_review", "proposals": [], "reason": "no same-panel official international source"}
    years = {r.get("intake_year") for r in rows if r.get("intake_year")}
    if len(years) > 1:
        return {"status": "needs_review", "proposals": [], "reason": "conflicting institutional intake years"}
    months = sorted({m for r in rows for m in (r.get("intake_months") or [])})
    source_urls = sorted({r["source_url"] for r in rows if r.get("source_url")})
    proposal = {
        "audience": "international",
        "intake_months": months,
        "source_urls": source_urls,
        "source_relationship": "selector_option",
        "selectors": [
            {
                "container": row.get("container"),
                "option": row.get("value"),
                "audience": row.get("audience"),
                "source_url": row.get("source_url"),
                "intake_months": row.get("intake_months") or [],
                "intake_year": row.get("intake_year"),
            }
            for row in rows
        ],
    }
    if source_urls:
        proposal["english"] = {
            "central_page": source_urls[0],
            "relationship": "linked_official_source",
        }
    return {"status": "accepted", "proposals": [proposal]}


def inspect_page(url: str, html: str, config=None) -> dict:
    if urlsplit(url).path == "/robots.txt":
        lines = [line.strip() for line in html.splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
        if re.search(r"<[a-z!/]", html, re.I) or (
            lines and not any(re.match(
                r"(?i)(?:user-agent|allow|disallow|sitemap|crawl-delay)\s*:", line
            ) for line in lines)
        ):
            return {"url": url, "classification": "unsupported_content",
                    "reason": "robots.txt did not return a verifiable robots policy"}
        extra_hosts = getattr(getattr(config, "discovery", None), "allowed_extra_hostnames", ())
        sources = [
            value.strip() for value in re.findall(r"(?im)^sitemap:\s*(\S+)", html)
            if official_url(value.strip(), url, extra_hosts)
        ]
        return {"url": url, "classification": "robots",
                "links": [{"url": value} for value in dict.fromkeys(sources)],
                "reason": "Official sitemap declarations; not course evidence"}
    # A decoded UTF-8 BOM is not stripped by str.lstrip(). Worcester's
    # published sitemap includes it; treating that XML as HTML loses every
    # location and incorrectly reports a missing main/article region.
    # Normalize only the sniffing prefix. Pass the original document to the
    # bounded XML validator so its byte, entity and completeness checks remain.
    xml_prefix = html.lstrip("\ufeff \t\r\n")
    if xml_prefix.startswith("<?xml") or re.match(r"<(?:urlset|sitemapindex)\b", xml_prefix):
        from app.services.scraper.repair_sitemap_evidence import inspect_sitemap
        return inspect_sitemap(url, html, byte_limit=_MAX_SITEMAP_BYTES,
                               link_limit=_MAX_SITEMAP_LOCATIONS)
    """Classify using shared gates and visible, course-owned positive evidence."""
    from app.services.scraper.challenge_shell import is_challenge_shell

    result = {"url": url, "classification": "unconfirmed", "reason": "", "fields": [],
              "links": [], "html": html, "owned_html": ""}
    if is_challenge_shell(html):
        return {**result, "classification": "challenge", "reason": "Challenge shell, not course evidence"}
    # Legacy CMS navigation stubs declare their destination in HTML rather
    # than an HTTP Location. Treat this only as a proposed move: fetch() still
    # checks both URLs against verified robots policy within its two-hop cap.
    if len(html) < 2_000:
        from bs4 import BeautifulSoup
        stub = BeautifulSoup(html, "html.parser")
        refresh = stub.find("meta", attrs={"http-equiv": re.compile("^refresh$", re.I)})
        content = refresh.get("content", "") if refresh else ""
        match = re.fullmatch(r"\s*\d+\s*;\s*url\s*=\s*['\"]?([^'\"<>]+?)['\"]?\s*", content, re.I)
        if match:
            target = official_course_redirect(url, match.group(1))
            if target:
                return {**result, "classification": "canonical_redirect", "reason": target}
    if _incomplete_course_template(html):
        return {**result, "classification": "source_render_failure",
                "reason": "Official course components failed to render; not listing or course evidence"}
    from app.services.scraper.extractors.acadia_html import scope_programme_html
    soup = _sanitized_visible_document(scope_programme_html(html, url))
    # This template puts the selected programme's labelled facts in a sibling
    # aside, outside main. Copy only its own bounded Program Details block,
    # not the whole sidebar or neighbouring programme cards.
    primary = soup.select_one("main.program-transition-main:has(h1)")
    container = soup.select_one("#program-container")
    if (primary and container and len(soup.select("main.program-transition-main")) == 1
            and primary.parent is not None and container in primary.parent.descendants):
        from copy import deepcopy
        heading = primary.find("h1").get_text(" ", strip=True).casefold()
        for block in container.select("aside.transition-highlights .side-cell-fullwidth"):
            label = block.find("h4")
            credential = block.find("dt", string=re.compile(r"^\s*Credential\s*$", re.I))
            value = credential.find_next_sibling("dd") if credential else None
            if (label and label.get_text(" ", strip=True) == "Program Details"
                    and value and value.get_text(" ", strip=True).casefold() == heading
                    and len(str(block)) < 12_000):
                primary.append(deepcopy(block))
    result["has_pagination"] = bool(
        soup.select('[rel=next], .pagination, [class*=load-more], [id*=load-more]')
        or any(re.search(r"\b(?:load more|next page|show more courses)\b", node.get_text(" ", strip=True), re.I)
               for node in soup.select("button, a"))
    )
    extra_hosts = getattr(getattr(config, "discovery", None), "allowed_extra_hostnames", ())
    # Preserve result-card titles before removing shared header/navigation
    # elements. These links are candidates, never single-course field proof.
    primary = soup.select_one("main, [role=main]")
    heading = primary.find("h1") if primary else None
    if heading and re.search(
        r"^(?:search(?: for)?|find(?: your)?|browse|explore|all)\b.{0,150}"
        r"\b(?:courses?|programmes?|degrees?)\b",
        heading.get_text(" ", strip=True), re.I,
    ):
        candidates = {}
        for card in primary.select("article, .course-card, .course-result, .search-result"):
            for link in _course_links_in_region(card, url, extra_hosts):
                candidates.setdefault(link["url"], link)
        if len(candidates) >= 2:
            return {**result, "classification": "listing", "links": list(candidates.values()),
                    "reason": "Course-finder result cards; candidates only, not course-owned facts"}
    # A canonical is advisory metadata, not proof that the fetched official
    # page is owned by another host. Keep on-host visible evidence in play;
    # request eligibility and link eligibility are still enforced separately.
    for node in soup.select("nav, footer, header, aside, [role=navigation]"):
        # A header inside primary content can own the course H1 and facts.
        # Shared site headers/navigation still cannot supply course authority.
        if (node.name == "header" and node.find("h1")
                and node.find_parent(["main", "article"])):
            continue
        node.decompose()
    # Prefer the page's primary content over article cards that happen to
    # precede it in document order. Some course sites use a body-level
    # div.main for the course, with unrelated <article> cards elsewhere.
    region = soup.select_one("main, [role=main]")
    if region is None:
        region = next((node for node in soup.select("article") if node.find("h1")), None)
    if region is None:
        region = soup.select_one("body > div.main:has(h1)")
    if region is None:
        region = _fallback_course_region(soup)
    if region is None:
        # Missing course scope must not turn shared footer/legal text into proof.
        page = classify_page(str(soup), url)
        links = list(page["course_links"])
        linked_urls = {row["url"] for row in links}
        for link in _course_links_in_region(soup, url, extra_hosts):
            if link["url"] not in linked_urls:
                links.append(link)
                linked_urls.add(link["url"])
        return {**result, "classification": "listing" if links else "unconfirmed",
                "reason": "No identifiable course-owned main/article region",
                "links": links}
    for node in region.select(_RELATED_COURSE_SELECTOR):
        node.decompose()
    title_node = region.find("h1")
    title = title_node.get_text(" ", strip=True) if title_node else ""
    if re.fullmatch(
        r"(?:our\s+)?(?:faculty(?:\s+and\s+staff)?|staff|(?:student\s+)?resources|"
        r"contact(?:\s+us)?|frequently\s+asked\s+questions|faqs?|"
        r"tuition(?:\s+(?:and|&)\s+fees)?)", title, re.I,
    ):
        return {**result, "title": title, "classification": "non_course",
                "reason": "Programme support-page heading; parent programme facts are not page identity"}
    fields = []
    for node in region.select("dt, tr, h2, h3, p, li, [class], [id]"):
        text = node.get_text(" ", strip=True)
        # Audience-labelled prices are often near the end of the page, below
        # many repeated duration/entry blocks. They need not say "tuition":
        # ULaw labels them "International students (Overseas Fee Payer)".
        audience_price = (
            re.search(r"\b(?:international|overseas)\b", text, re.I)
            and re.search(r"(?:[£$€]\s*\d|\d[\d,]*\s*(?:GBP|AUD|USD|EUR))", text, re.I)
        )
        if (not _LABEL.search(text) and not audience_price) or len(text) > 350:
            continue
        if node.name in ("dt", "h2", "h3"):
            sibling = node.find_next_sibling()
            if sibling:
                text += ": " + sibling.get_text(" ", strip=True)[:250]
        if not re.search(r"[:\d]", text) and len(text.split()) < 3:
            continue
        selector = node.name
        if node.get("id") and re.fullmatch(r"[\w-]+", node["id"]):
            selector += "#" + node["id"]
        elif node.get("class"):
            selector += "".join("." + cls for cls in node["class"][:2] if re.fullmatch(r"[\w-]+", cls))
        if text not in {f["text"] for f in fields}:
            field = {"selector": selector, "text": text[:400]}
            actual_text = node.get_text(" ", strip=True)
            if text != actual_text:
                field["selector_text"] = actual_text[:400]
                field["text_scope"] = "label_and_next_sibling"
                if (node.get("id") and re.fullmatch(r"[A-Za-z_][\w-]*", node["id"])
                        and len(region.find_all(id=node["id"])) == 1):
                    field["value_selector"] = selector + " + *"
            fields.append(field)
    owned_html = str(region)
    page = classify_page(owned_html, url)
    course_links = list(page["course_links"])
    linked_urls = {row["url"] for row in course_links}
    for link in _course_links_in_region(region, url, extra_hosts):
        if link["url"] not in linked_urls:
            course_links.append(link)
            linked_urls.add(link["url"])
    audience_evidence = extract_audience_option_evidence(
        owned_html, url, url, extra_hosts
    )
    # Preserve bounded evidence from every field family rather than the first
    # twelve DOM matches (usually duplicate entry/mode blocks). This is prompt
    # evidence only: mixed fees/bursaries still must pass field_authority_html
    # and fresh two-page rule validation before any configuration is saved.
    def evidence_priority(field):
        text = field["text"]
        if (re.search(r"\b(?:international|overseas)\b", text, re.I)
                and re.search(r"[£$€]\s*\d|\d[\d,]*\s*(?:GBP|AUD|USD|EUR)", text, re.I)):
            return 0
        if re.search(r"\b(?:campus|location)\s*:", text, re.I):
            return 1
        if re.search(r"\bIELTS\b", text, re.I):
            return 2
        return 3
    prompt_fields = sorted(fields, key=evidence_priority)[:12]
    result.update(title=title, snippet=region.get_text(" ", strip=True)[:1400],
                  fields=prompt_fields, owned_html=owned_html, links=course_links,
                  audience_evidence=audience_evidence)
    result["fee_source_links"] = list(dict.fromkeys(
        urldefrag(urljoin(url, node["href"]))[0]
        for node in region.select("a[href]")
        if re.search(r"\b(?:fees?|tuition)\b", node.get_text(" ", strip=True), re.I)
        and not node["href"].startswith("#")
        and official_url(urljoin(url, node["href"]), url, extra_hosts)
        and urldefrag(urljoin(url, node["href"]))[0] != urldefrag(url)[0]
    ))[:3]
    blocked, reason = is_blocked_page(url, title)
    url_override = blocked and reason in {"marketing_page", "category_landing_page_url_block"} and not is_blocked_page(None, title)[0]
    if blocked and not url_override:
        return {**result, "classification": "listing" if page["page_type"] == "listing" or course_links else "non_course",
                "reason": f"Shared page gate: {reason}"}
    if re.fullmatch(r"(?:our )?(?:partners|partnerships|terms(?: and conditions)?|privacy policy)", title, re.I):
        return {**result, "classification": "non_course", "reason": "Partner directory or legal page"}
    non_degree = getattr(getattr(config, "filters", None), "non_degree", None)
    options = {
        key: getattr(non_degree, key, ())
        for key in ("allow_url_patterns", "allow_title_patterns", "force_url_patterns", "force_title_patterns")
    }
    candidate, reason, _ = classify_static_course_page(url, owned_html, **options)
    field_text = " ".join(f["text"] for f in fields)
    facts = set()
    for field in fields:
        text = field["text"]
        if (
            re.search(r"\b(?:qualification|credential|award|degree)\b", text, re.I)
            and _AWARD.search(text)
        ):
            facts.add("award")
        if re.search(
            r"\b(?:duration|course length|length)\b.{0,40}"
            r"(?:\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten)"
            r"\b.{0,15}\b(?:years?|months?|weeks?)\b", text, re.I,
        ):
            facts.add("duration")
        if re.search(r"\b(?:study mode|mode of study)\b.{0,40}\b(?:full.time|part.time|campus|blended|online)\b", text, re.I):
            facts.add("mode")
        if re.search(r"\bielts\b.{0,50}\b[4-9](?:\.\d)?\b", text, re.I):
            facts.add("english")
        if (re.search(r"\binternational\b.{0,40}\b(?:fee|tuition)\b.{0,40}\d", text, re.I)
                or re.search(
                    r"\b(?:tuition\s+fees?|fees?)\b.{0,60}\binternational\b.{0,180}"
                    r"(?:[£$€]\s*\d|\b(?:GBP|AUD|USD|EUR)\s*\d)", text, re.I,
                )):
            facts.add("fee")
        if re.search(r"\b(?:campus|location)\b\s*:\s*[A-Z][a-z]{2,}", text):
            facts.add("location")
    owned_award = "award" in facts
    from app.services.scraper.extractors.acadia_html import programme_overview_evidence
    programme_overview = programme_overview_evidence(owned_html, url)
    if programme_overview:
        # The normal extractor uses the same scoped programme document.
        # A named award plus its own curriculum/duration is course identity,
        # not permission to borrow fees or requirements from shared widgets.
        facts.update(("award", "course_structure"))
        owned_award = True
        result["programme_identity_evidence"] = programme_overview
    # Some course heroes split the subject, award and UCAS code into siblings.
    # Bound ownership to the title's small wrapper; never scan the whole page
    # or use this to waive a shared URL/category gate.
    owner = title_node.parent if title_node else None
    for _ in range(4):
        if (owner is None or blocked or is_generic_course_category_name(title)
                or not facts.intersection({"duration", "mode", "english", "fee", "location"})):
            break
        text = owner.get_text(" ", strip=True)
        if len(text) > 900 or len(owner.select("h1")) != 1:
            break
        if (_AWARD.search(text) and re.search(
            r"\bUCAS\s+(?:course\s+)?code\s*:?\s*[A-Z0-9]{4}\b", text, re.I
        )):
            owned_award = True
            facts.update(("award", "course_code"))
            break
        if owner is region:
            break
        owner = owner.parent
    # Some degree templates present the award in H1 and the UCAS identifier,
    # duration and delivery together in a compact header, without repeating
    # "Qualification:" or "Study mode:". This is course-owned identity, not
    # page-wide keyword evidence. Related cards/navigation were removed above.
    ucas_header = next((
        field["text"] for field in fields
        if re.search(r"\bUCAS\s+(?:course\s+)?code\s*:\s*[A-Z0-9]{4}\b", field["text"], re.I)
        and re.search(r"\b(?:duration|course length)\s*:\s*\d", field["text"], re.I)
        and re.search(r"\b(?:full|part)[ -]time\b", field["text"], re.I)
    ), None)
    if ucas_header and _AWARD.search(title) and not is_generic_course_category_name(title):
        owned_award = True
        facts.update(("award", "mode"))
    if candidate == OBVIOUS_NON_DEGREE and not (owned_award and reason == "non_degree_url"):
        return {**result, "classification": "non_degree", "reason": reason}
    # A title alone (including a degree title on a partner/legal page) is never
    # enough. Conversely a short/nonstandard title is not negative evidence.
    positive = len(facts) >= 2 and (
        owned_award or candidate == "likely_degree"
    )
    if is_generic_course_category_name(title) and not owned_award:
        return {**result, "classification": "listing", "reason": "Shared category gate; no course-owned award"}
    if not positive:
        return {**result, "classification": "listing" if course_links else "unconfirmed",
                "reason": "No positive course-owned award and field evidence"}
    if url_override and not owned_award:
        return {**result, "classification": "unconfirmed",
                "reason": "URL exception requires an explicit course-owned award"}
    # Explicit, course-owned negative availability is never repaired away.
    from app.services.scraper.pipelines.single_course import _is_domestic_only_page, _is_parttime_only_page
    from app.services.scraper.guards import is_confirmed_host_online_only_page
    if _is_domestic_only_page(owned_html, url):
        return {**result, "classification": "ineligible", "reason": "Shared international course eligibility gate"}
    from app.services.scraper.extractors.eligibility import _NEG
    from bs4 import BeautifulSoup
    from app.services.scraper.acap_source import eligibility_html
    eligibility_region = BeautifulSoup(eligibility_html(str(region), url), "html.parser")
    if _NEG.search(eligibility_region.get_text(" ", strip=True)):
        return {**result, "classification": "ineligible", "reason": "Explicit international-audience exclusion"}
    review_warnings = []
    if (is_confirmed_host_online_only_page(owned_html, url) or re.search(
            r"\b(?:study mode|mode of study|delivery)\b\s*[:\-]?\s*online\s+only\b",
            region.get_text(" ", strip=True), re.I)):
        review_warnings.append("online_only")
    if (_is_parttime_only_page(owned_html) or re.search(
            r"\b(?:duration|study mode|mode of study)\b.{0,50}\b(?:part.time only|only (?:available )?part.time)\b",
            field_text, re.I)):
        review_warnings.append("part_time_only")
    return {**result, "classification": "course",
            "review_only": bool(review_warnings), "review_warnings": review_warnings,
            "url_gate_override_required": bool(url_override),
            "reason": "Visible course-owned award/identity and multiple course fields"}


def passes(url: str, discovery: dict) -> bool:
    """All effective configurable URL gates; no raw-count success heuristic."""
    if is_intentionally_excluded_course_url(url):
        return False
    for key in ("allow_url_patterns", "course_detail_url_patterns"):
        patterns = discovery.get(key) or []
        if patterns and not any(re.search(p, url, re.I) for p in patterns):
            return False
    if any(re.search(p, url, re.I) for p in discovery.get("block_url_patterns") or []):
        return False
    must = discovery.get("must_contain") or []
    return not must or any(value.lower() in url.lower() for value in must)


def field_authority_html(field: str, html: str) -> str:
    """Keep only bounded labelled international tuition / IELTS evidence.

    A main-region domestic price or scholarship is still not tuition authority.
    Ambiguous mixed-audience blocks fail closed rather than borrowing a number.
    """
    if field not in ("international_fee", "ielts_overall"):
        return html
    soup = _sanitized_visible_document(html)
    selected = []
    for node in soup.select("p, tr, dl, section, div, li, span"):
        text = node.get_text(" ", strip=True)
        if len(text) > 500:
            continue
        if field == "international_fee":
            good = (
                re.search(r"\binternational\b", text, re.I)
                and re.search(r"\b(?:tuition|course fees?|annual fees?|fees?)\b", text, re.I)
                and re.search(r"\d[\d,]{2,}", text)
                and not re.search(r"\b(?:domestic|home students?|scholarship|bursary|deposit|application|accommodation|living cost|non.tuition)\b", text, re.I)
            )
        else:
            good = re.search(r"\bIELTS\b.{0,80}\b[4-9](?:\.\d)?\b", text, re.I)
        if good:
            selected.append(str(node))
    return "\n".join(selected)


def canonical_slash_redirect(original: str, location: str) -> str | None:
    """Only a publisher-declared, same-origin HTTPS trailing-slash canonicalisation."""
    try:
        target = urldefrag(urljoin(original, location))[0]
        before, after = urlsplit(original), urlsplit(target)
        if (
            before.scheme == after.scheme == "https"
            and before.netloc == after.netloc
            and not before.query and not after.query
            and before.path not in {"", "/"}
            and before.path != after.path
            and before.path.rstrip("/") == after.path.rstrip("/")
            and official_url(target, original)
        ):
            return target
    except ValueError:
        pass
    return None


def official_course_redirect(original: str, location: str) -> str | None:
    """Publisher-declared course/catalogue move, never an arbitrary redirect."""
    try:
        from app.services.scraper.repair_source_urls import is_catalogue_source
        target = urldefrag(urljoin(original, location))[0]
        before, after = urlsplit(original), urlsplit(target)
        if (
            before.scheme == after.scheme == "https"
            and before.netloc == after.netloc
            and before.query == after.query
            and before.path != after.path
            and not before.username and not after.username
            and (all(re.search(r"/(?:courses?|programmes?|programs?)/[^/]+", p.path, re.I)
                     for p in (before, after))
                 or all(is_catalogue_source(value) for value in (original, target)))
            and official_url(target, original)
        ):
            return target
    except ValueError:
        pass
    return None


class LiveRepairEvidence:
    def __init__(self, ctx: dict, limits: dict | None = None):
        limits = limits or {}
        self.ctx = ctx
        self.max_pages = bounded_limit(limits, "max_live_pages", 12)
        self.max_seconds = bounded_limit(limits, "max_live_seconds", 180)
        from app.services.scraper.directory_catalogue import directory_roots
        self.directory_roots = directory_roots(ctx.get("requested_course_urls") or [])
        if self.directory_roots and (ctx.get("catalogue_recovery") or ctx.get("provider_failure")):
            # Explicit directory-source repair is a distinct read-only scope.
            # Count every physical request, including robots and fresh replay,
            # against the same durable worker ledger; ordinary repairs stay 12/180.
            self.max_pages = bounded_limit(limits, "max_directory_pages", 128)
            self.max_seconds = bounded_limit(limits, "max_directory_seconds", 600)
        self.fetch_seconds = bounded_limit(limits, "fetch_timeout_seconds", 20)
        self.fetch_elapsed_seconds = 0.0
        self.pages_checked = 0
        self.records: list[dict] = []
        self.initial: dict[str, dict] = {}
        self.validation_pages: dict[str, dict] = {}
        self.config = ctx.get("effective_config")
        if self.config is None:
            from app.services.scraper.config.loader import get_config_for_host
            self.config = get_config_for_host(
                hostname=urlsplit(ctx["scrape_url"]).hostname or "",
                name=ctx["uni_name"], scrape_url=ctx["scrape_url"],
                university_id=ctx["university_id"],
                db_scrape_config=ctx.get("scrape_config_snapshot") or {},
                create_missing_stub=False,
            )
        self.extra_hosts = getattr(self.config.discovery, "allowed_extra_hostnames", ())
        if not self.directory_roots and getattr(self.config.discovery, "official_catalogue_fallback", False):
            self.directory_roots = directory_roots(getattr(self.config.discovery, "seed_urls", []))
            if self.directory_roots:
                self.max_pages = bounded_limit(limits, "max_directory_pages", 128)
                self.max_seconds = bounded_limit(limits, "max_directory_seconds", 600)

    async def fetch(self, url: str, *, _canonical_followed: int = 0) -> dict:
        # The live-evidence time budget covers network activity only. AI
        # deliberation and deterministic rule replay must not consume the
        # remaining fetch allowance between probe and validation.
        remaining = self.max_seconds - self.fetch_elapsed_seconds
        record = {"url": url, "classification": "budget_exhausted", "reason": "Live page/time budget exhausted"}
        if not official_url(url, self.ctx["scrape_url"], self.extra_hosts):
            record.update(classification="unsafe_url", reason="Not an official university host")
        elif self.pages_checked < self.max_pages and remaining > 0:
            timeout = min(self.fetch_seconds, remaining)
            from app.services.worker_fencing import reserve_live_fetch, refund_live_fetch
            timeout = await reserve_live_fetch(self.max_pages, self.max_seconds, timeout)
            if timeout <= 0:
                self.records.append(record)
                return record
            self.pages_checked += 1
            token = current_uni_config.set(self.config)
            fetch_started = time.monotonic()
            try:
                html, failure, reason = await asyncio.wait_for(
                    _fetch_official(url, self.config, timeout), timeout=timeout
                )
                record = ({"url": url, "classification": failure, "reason": reason}
                          if failure else inspect_page(url, html, self.config))
                if not failure:
                    record["_source_html"] = html
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                record = {"url": url,
                          "classification": ("challenge" if status in {401, 403, 429}
                                             else "not_published" if status in {404, 410}
                                             else "network_failure"),
                          "reason": f"HTTP {status}; official source access could not be verified"}
            except Exception as exc:
                record.update(classification="network_failure", reason=type(exc).__name__)
            finally:
                elapsed = max(0.0, time.monotonic() - fetch_started)
                self.fetch_elapsed_seconds += elapsed
                current_uni_config.reset(token)
                await refund_live_fetch(timeout, elapsed)
        self.records.append(record)
        if record.get("classification") == "canonical_redirect":
            target = (canonical_slash_redirect(url, record.get("reason", ""))
                      or official_course_redirect(url, record.get("reason", "")))
            policy_url = urljoin(url, "/robots.txt")
            policy = next((row.get("_source_html") for row in reversed(self.records)
                           if row.get("url") == policy_url and row.get("classification") == "robots"
                           and row.get("_source_html")), None)
            allowed = False
            if target and _canonical_followed < 2 and not policy:
                known = any(row.get("url") == policy_url for row in self.records)
                if not known:
                    checked_policy = await self.fetch(policy_url, _canonical_followed=True)
                    if checked_policy.get("classification") == "robots":
                        policy = checked_policy.get("_source_html")
            if policy and target and _canonical_followed < 2:
                from app.services.scraper.directory_catalogue import robots_policy
                permits, delay = robots_policy(policy)
                allowed = permits(url) and permits(target) and delay <= self.fetch_seconds
                if allowed and delay:
                    await asyncio.sleep(delay)
            if allowed:
                record.update(classification="canonical_alias", reference_only=True,
                              reason="Publisher canonical URL; both paths permitted by verified robots.txt")
                checked = await self.fetch(target, _canonical_followed=_canonical_followed + 1)
                return {**checked, "url": url,
                        "canonical_url": checked.get("canonical_url") or target}
            record.update(classification="network_failure",
                          reason="Canonical redirect refused: verified source policy required, or redirect loop")
        return record

    async def probe(self) -> dict:
        if self.ctx.get("catalogue_recovery") and not self.ctx.get("provider_failure"):
            from app.services.scraper.official_catalogue_repair import discover_official_catalogue
            # Three source checks plus two course checks leave at least half
            # the ordinary twelve-page budget for independent fresh validation.
            self.fallback = await discover_official_catalogue(self)
            candidates = self.fallback["sample"] or list(dict.fromkeys(
                list(self.ctx.get("requested_course_urls") or [])
                + list(self.ctx.get("repair_course_url_sample") or [])
            ))
            alternatives = self.fallback.get("sample_alternatives") or []
            candidates = list(dict.fromkeys(candidates + alternatives))
            for url in candidates[:4 if alternatives else 2]:
                if official_url(url, self.ctx["scrape_url"], self.extra_hosts):
                    self.initial[url] = await self.fetch(url)
                from app.services.scraper.repair_source_urls import programme_identity
                selected = {}
                for candidate, record in self.initial.items():
                    if record["classification"] == "course" and not is_intentionally_excluded_course_url(candidate):
                        selected.setdefault(programme_identity(candidate), candidate)
                if len(selected) >= 2:
                    self.catalogue_sample = list(selected.values())[:2]
                    break
            return self.audit()
        if self.ctx.get("provider_failure"):
            from app.services.scraper.official_catalogue_repair import discover_official_catalogue
            self.fallback = await discover_official_catalogue(self)
            for url in list(dict.fromkeys(
                self.fallback["sample"] + (self.fallback.get("sample_alternatives") or [])
            ))[:4]:
                self.initial[url] = await self.fetch(url)
                if self.directory_roots:
                    from app.services.scraper.repair_source_urls import programme_identity
                    selected = {}
                    for candidate, record in self.initial.items():
                        if record["classification"] == "course" and not is_intentionally_excluded_course_url(candidate):
                            selected.setdefault(programme_identity(candidate), candidate)
                    if len(selected) >= 2:
                        self.catalogue_sample = list(selected.values())[:2]
                        break
            return self.audit()
        # Reserve half the entire session budget for fresh, pre-apply validation.
        limit = min(6, self.max_pages // 2)
        # Probe the actual failed rows before generic, name-ranked candidates.
        # Critical populated values take priority over completeness percentages,
        # but retain a missing-location target when one is explicitly recorded.
        quality = self.ctx.get("critical_quality") or {}
        affected = quality.get("affected_rows") or []
        missing_location = [
            row.get("url") for row in affected
            if not row.get("course_location") and row.get("url")
        ][:1]
        missing_fees = list(dict.fromkeys(self.ctx.get("missing_fee_urls") or []))
        # Sample across actual missing-fee rows instead of repeatedly probing
        # the first department in a catalogue (often domestic-only health courses).
        fee_targets = [
            missing_fees[min(len(missing_fees) - 1, len(missing_fees) * n // 3)]
            for n in (1, 2)
        ] if missing_fees else []
        targets = list(dict.fromkeys(
            list(self.ctx.get("requested_course_urls") or [])
            + missing_location
            + [row.get("url") for row in affected if row.get("url")]
            + list(quality.get("critical_urls") or [])
            + fee_targets
            + list(self.ctx.get("repair_course_url_sample") or [])
        ))
        # Rank likely detail routes ahead of contaminated historical gap
        # rows. These are probe priorities, not exceptions to live validation.
        if missing_location or affected or missing_fees:
            targets.sort(key=lambda candidate: not bool(re.search(
                r"/(?:courses?|programmes?|programs?)/[^/]+", urlsplit(candidate).path,
                re.I,
            )))
        course_candidates = [
            url for url in targets
            if not is_intentionally_excluded_course_url(url)
        ][:4]
        # Badly contaminated review sets have navigation pages with every
        # field missing. Do not let those consume the whole evidence sample.
        # Reserve two slots for rows with populated fee + English evidence,
        # then revalidate their identity on the live page (never trust storage
        # as proof). Keep affected targets and a replacement in case a
        # historical anchor is now unpublished or ineligible.
        recent = self.ctx.get("recent_course_urls") or []
        anchor_candidates = recent if len(recent) >= 2 else (
            recent + list(self.ctx.get("field_complete_course_urls") or [])
        )
        anchors = list(dict.fromkeys(
            url for url in anchor_candidates
            if official_url(url, self.ctx["scrape_url"], self.extra_hosts)
            and not is_intentionally_excluded_course_url(url)
        ))
        if anchors:
            selected = [anchors[0]]
            if len(anchors) > 1:
                selected.append(anchors[len(anchors) // 2])
            course_candidates = list(dict.fromkeys(
                list(self.ctx.get("requested_course_urls") or []) + selected + course_candidates
            ))[:4]
        passed = [
            url for url in self.ctx.get("passed_sample") or []
            if not is_intentionally_excluded_course_url(url)
        ][:2]
        sitemap_candidates = []
        # A high discovered-link count can coexist with zero usable courses:
        # homepage navigation and asset URLs are not course evidence. Spend
        # one of the existing six probe slots on the configured official
        # sitemap when there are no known course/passed samples, then use
        # bounded, filtered detail candidates before following navigation.
        sitemap_url = getattr(self.config.discovery, "sitemap_url", None)
        if (not sitemap_url and not course_candidates and not passed
                and limit >= 4 and getattr(self.config.discovery, "use_wayback", False)):
            # Archived URL volume is not current course evidence. Use the
            # site's own sitemap declaration, not a guessed vendor endpoint.
            robots_url = urljoin(self.ctx["scrape_url"], "/robots.txt")
            robots = await self.fetch(robots_url)
            self.initial[robots_url] = robots
            sources = robots.get("links") or []
            sitemap_url = sources[0]["url"] if sources else urljoin(self.ctx["scrape_url"], "/sitemap.xml")
        if not course_candidates and not passed and sitemap_url and limit >= 3:
            sitemap = await self.fetch(sitemap_url)
            self.initial[sitemap_url] = sitemap
            if sitemap.get("classification") == "sitemap_index":
                # Reserve at least two of the existing probe slots for actual
                # course pages. No unbounded recursive sitemap traversal.
                children = [
                    link["url"] for link in sitemap.get("links") or []
                    if official_url(link["url"], self.ctx["scrape_url"], self.extra_hosts)
                ]
                collected = []
                for child in list(dict.fromkeys(children))[:min(2, max(0, limit - 3))]:
                    child_map = await self.fetch(child)
                    self.initial[child] = child_map
                    if child_map.get("classification") == "sitemap":
                        collected.extend(child_map.get("links") or [])
                sitemap = {"classification": "sitemap", "links": collected,
                           "coverageComplete": False, "candidateOnly": True}
            if sitemap.get("classification") == "sitemap":
                from app.services.scraper.ai_repair_agent import _is_course_url
                from app.services.scraper.official_catalogue_repair import _sitemap_sample, _sitemap_candidate_rank

                eligible = list(dict.fromkeys(
                    link["url"] for link in sitemap.get("links") or []
                    if isinstance(link, dict) and isinstance(link.get("url"), str)
                    and official_url(link["url"], self.ctx["scrape_url"], self.extra_hosts)
                    # Existing discovery filters may be the defect under
                    # repair. Apply them only in discovery_validation, after
                    # fresh course-owned evidence has been collected.
                    and (_is_course_url(link["url"]) or _sitemap_candidate_rank(link["url"])[0] <= 1)
                    and not is_intentionally_excluded_course_url(link["url"])
                ))
                sitemap_candidates = _sitemap_sample(eligible, {}, min(4, limit - 2))
                course_candidates = sitemap_candidates
        seeds = set(course_candidates + passed)
        explicit_repair_urls = list(self.ctx.get("repair_url_sample") or [])
        repair_urls = explicit_repair_urls or list(self.ctx.get("dropped_sample") or [])
        # If no known course or passed page was supplied, retain a small
        # explicit repair sample ahead of opportunistic navigation links.
        # Known course/passed targets keep their existing higher priority.
        priority_urls = seeds or set(explicit_repair_urls[:2])
        pending = list(dict.fromkeys(
            [self.ctx["scrape_url"]] + course_candidates + passed
            + repair_urls
        ))
        fee_sources = []
        while pending and len(self.initial) < limit:
            # A course-linked central fee page is diagnostic reference material,
            # not a course candidate or authority for a course's numeric fee.
            # Use at most one remaining probe slot, never a validation slot or
            # a slot reserved for an affected course.
            if (fee_sources and len(self.initial) == limit - 1
                    and not any(url in seeds for url in pending)):
                source_url, linked_from = fee_sources[0]
                reference = await self.fetch(source_url)
                reference.update(reference_only=True, linked_from=linked_from)
                break
            url = urldefrag(pending.pop(0))[0]
            if url in self.initial or is_intentionally_excluded_course_url(url):
                continue
            record = await self.fetch(url)
            self.initial[url] = record
            if record.get("classification") == "course":
                for source_url in record.get("fee_source_links") or []:
                    if source_url not in self.initial and source_url not in seeds:
                        fee_sources.append((source_url, url))
            linked = []
            for link in record.get("links") or []:
                candidate = urljoin(url, link["url"])
                if (candidate not in self.initial and candidate not in pending
                        and not is_intentionally_excluded_course_url(candidate)):
                    linked.append(candidate)
            # Broken discovery filters are exactly what this probe diagnoses.
            # Rank conventional detail routes before navigation without applying
            # those filters; every candidate still needs fresh owned evidence.
            linked.sort(key=lambda candidate: (
                not bool(re.fullmatch(
                    r"(?:/courses/[^/]+|/study/(?:undergraduate|postgraduate)/[^/]+)/?",
                    urlsplit(candidate).path, re.I,
                )),
            ))
            # Neither root navigation nor links from the first course may
            # consume the budget before the remaining priority targets are
            # checked. After those targets, fresh catalogue links beat stale
            # dropped URLs.
            index = max(
                (i + 1 for i, candidate in enumerate(pending) if candidate in priority_urls),
                default=0,
            )
            pending[index:index] = linked
        return self.audit()

    def audit(self) -> dict:
        courses = sum(r["classification"] == "course" for r in self.records)
        failures = sum(r["classification"] in _FAILURES for r in self.records)
        adequate = courses > 0 and not self.discovery_needed(self.ctx.get("effective_discovery") or {})
        fallback = getattr(self, "fallback", None) or {}
        partial = fallback.get("partial_candidates") or []
        result = {
            "status": "accepted" if adequate else "blocked" if failures and not courses else "needs_review",
            "accepted": adequate,
            "pages_checked": self.pages_checked, "course_pages": courses,
            "rejected_pages": sum(r["classification"] in _REJECTED for r in self.records),
            "failures": failures,
            "reason": ("Bounded live evidence; full scrape verification still required" if courses
                       else "No positive live course evidence; no automatic apply is safe"),
            "samples": [{k: r.get(k) for k in ("url", "classification", "reason", "title", "snippet", "fields", "audience_evidence", "fee_source_links", "reference_only", "linked_from", "url_gate_override_required")}
                        for r in self.records],
        }
        if not fallback.get("source") and fallback.get("source_failures") and not partial:
            result["source_failures"] = fallback["source_failures"]
            detail = "; ".join(
                f"{row['url']}: {row['reason']}" for row in fallback["source_failures"][:3]
            )
            result["reason"] = (
                f"Official catalogue could not be verified: {detail}. "
                f"{courses} course page(s) confirmed; no complete catalogue source established."
            )
        if fallback.get("coverage_scope"):
            result["catalogue_coverage"] = {
                "status": "configured_directories_checked" if fallback.get("source") else "partial",
                "scope": fallback["coverage_scope"],
                "candidate_count": len(fallback.get("candidates") or partial),
                "university_coverage": fallback.get("university_coverage", "unverified"),
                "directory_pages": len(fallback.get("directory_pages") or []),
                "sources": fallback.get("partial_sources") or [],
            }
            result["reason"] = (
                "Configured subject-directory coverage checked; university-wide "
                "coverage and full course extraction remain unverified."
            )
            result["source_read_limits"] = {
                "scope": "explicit_official_subject_directories",
                "max_pages": self.max_pages, "max_seconds": self.max_seconds,
            }
        if partial and not fallback.get("source") and not fallback.get("coverage_scope"):
            result["catalogue_coverage"] = {
                "status": "partial", "candidate_count": len(partial),
                "sources": fallback.get("partial_sources") or [],
            }
            result["reason"] = (
                f"Read {len(partial)} official course links from a partial catalogue; "
                f"{courses} course page(s) verified. Pagination and full catalogue "
                "coverage remain unverified; partial results cannot authorize catalogue repair."
            )
        return result

    def discovery_needed(self, discovery: dict) -> bool:
        known = self.ctx.get("passed_sample") or []
        return (
            bool((self.ctx.get("provider_failure") or self.ctx.get("catalogue_recovery"))
                 and hasattr(self, "fallback") and not self.fallback.get("source"))
            or
            bool((self.ctx.get("provider_failure") or self.ctx.get("catalogue_recovery"))
                 and not discovery.get("official_catalogue_fallback"))
            or
            not any(r["classification"] == "course" and not is_intentionally_excluded_course_url(url)
                    for url, r in self.initial.items())
            or any(r["classification"] == "course" and not is_intentionally_excluded_course_url(url)
                   and not passes(url, discovery)
                   for url, r in self.initial.items())
            or any(r.get("url_gate_override_required") and not any(
                re.search(p, url, re.I) for p in discovery.get("course_detail_url_patterns") or []
            ) for url, r in self.initial.items() if r["classification"] == "course")
            or any(url in known and r["classification"] in _REJECTED and passes(url, discovery)
                   for url, r in self.initial.items())
            or any(url in known and r["classification"] == "unconfirmed" and passes(url, discovery)
                   for url, r in self.initial.items())
        )

    def discovery_validation(self, before: dict, patch: dict) -> dict:
        after = {**before, **patch}
        courses = {url for url, r in self.initial.items()
                   if r["classification"] == "course" and not is_intentionally_excluded_course_url(url)}
        rejected = {url for url, r in self.initial.items()
                    if r["classification"] in _REJECTED and url in (self.ctx.get("passed_sample") or [])}
        old = {url for url in courses if passes(url, before) and (
            not self.initial[url].get("url_gate_override_required") or any(
                re.search(p, url, re.I) for p in before.get("course_detail_url_patterns") or []
            )
        )}
        new = {url for url in courses if passes(url, after)}
        bad_old = {url for url in rejected if passes(url, before)}
        bad_new = {url for url in rejected if passes(url, after)}
        reasons = []
        for url in new:
            if self.initial[url].get("url_gate_override_required") and not any(
                re.search(p, url, re.I) for p in after.get("course_detail_url_patterns") or []
            ):
                reasons.append("Live course needs a scoped course_detail_url_patterns exception")
        fallback = getattr(self, "fallback", {})
        fallback_sample = getattr(self, "catalogue_sample", None) or fallback.get("sample", [])
        fallback_sample_records = [(url, self.initial.get(url)) for url in fallback_sample]
        fallback_sample_courses = {
            url for url, record in fallback_sample_records
            if record and record.get("classification") == "course"
        }
        fallback_sample_safe = (
            len(fallback_sample_courses) >= 2
            and all(
                record
                and official_url(url, self.ctx["scrape_url"], self.extra_hosts)
                and record.get("classification") in {"course", "listing"}
                and (
                    record.get("classification") != "course"
                    or passes(url, after)
                )
                for url, record in fallback_sample_records
            )
        )
        fallback_source = fallback.get("source")
        from app.services.scraper.directory_catalogue import directory_roots
        roots = directory_roots((fallback.get("filter_patch") or {}).get("seed_urls") or [])
        directory = (
            fallback.get("coverage_scope") == "configured_subject_directories"
            and bool(roots) and fallback_source == roots[0]
        )
        strategy_fields = {"official_catalogue_fallback", *fallback.get("filter_patch", {})}
        if not directory:
            strategy_fields.add("sitemap_url")
        if patch.get("sitemap_url") and not official_url(
            patch["sitemap_url"], self.ctx["scrape_url"], self.extra_hosts
        ):
            reasons.append("Proposed sitemap is not an official configured university source")
        fallback_patch = (
            (self.ctx.get("provider_failure") or self.ctx.get("catalogue_recovery"))
            and patch.get("official_catalogue_fallback") is True
            and set(patch) == strategy_fields
            and all(patch.get(key) == value for key, value in
                    fallback.get("filter_patch", {}).items())
            and isinstance(fallback_source, str) and bool(fallback_source)
            and official_url(fallback_source, self.ctx["scrape_url"], self.extra_hosts)
            and (directory or patch.get("sitemap_url") == fallback_source)
            and len(new) >= 2
            and fallback_sample_safe
        )
        if set(patch) - {"allow_url_patterns", "block_url_patterns", "must_contain", "course_detail_url_patterns"} and not fallback_patch:
            reasons.append("Discovery strategy changes require a bounded provider replay not available in this probe")
        if not new:
            reasons.append("No positive live course candidate passes proposed filters")
        if old - new:
            reasons.append("Proposed filters lose known valid course candidates")
        for url, record in self.initial.items():
            if (record["classification"] in (_FAILURES | {"unconfirmed"})
                    and url in (self.ctx.get("passed_sample") or [])
                    and passes(url, before) and not passes(url, after)):
                reasons.append("Cannot drop an unconfirmed candidate based on title or transport failure")
        if bad_new:
            reasons.append("Proposed filters still admit observed non-course candidates")
        if patch and not ((new - old) or (bad_old - bad_new) or fallback_patch):
            reasons.append("No evidenced course rescue or contamination reduction")
        if not old and len(new) < max(1, (len(courses) + 1) // 2):
            reasons.append("Insufficient positive course rescue for total-loss discovery")
        return {"accepted": not reasons, "reasons": reasons, "courses": sorted(new),
                "preserved": sorted(old & new), "rejected_removed": sorted(bad_old - bad_new)}

    async def validate(self, discovery: dict, patch: dict, extraction: dict,
                       snapshot_validation: dict | None = None) -> dict:
        """Fresh actual fetches then pure rule replay, all before a config write."""
        report = self.discovery_validation(discovery, patch)
        reasons = report["reasons"]
        if patch.get("official_catalogue_fallback") and not reasons:
            from app.services.scraper.official_catalogue_repair import discover_official_catalogue
            fresh = await discover_official_catalogue(
                self, **({"source_url": self.fallback["source"]}
                         if not self.fallback.get("coverage_scope") else {}),
            )
            if fresh != self.fallback:
                reasons.append("Official catalogue changed during validation; no changes are safe")
        required = set(report["courses"])
        from .repair_fee_authority import FEE_EVIDENCE_GUARD
        rules = extraction.get("extraction_rules") or {}
        guarded_fee_only = (
            not patch and set(rules) == {"international_fee"}
            and rules["international_fee"].get("evidence_guard") == FEE_EVIDENCE_GUARD
        )
        scope_excluded = set()
        write_or_preservation_targets = set()
        for item in (snapshot_validation or {}).get("reports") or []:
            required.update(sample["url"] for sample in item.get("samples") or [] if sample.get("url"))
            write_or_preservation_targets.update(
                sample["url"] for sample in item.get("samples") or []
                if sample.get("url") and (
                    sample.get("before") not in (None, "") or sample.get("after") is not None
                )
            )
            if guarded_fee_only and item.get("field") == "international_fee":
                scope_excluded.update(
                    sample["url"] for sample in item.get("samples") or []
                    if sample.get("url") and sample.get("scope_excluded")
                    and sample.get("before") in (None, "") and sample.get("after") is None
                    and sample.get("method") == "ai_rule:fee_scope_unverified"
                )
        scope_excluded.difference_update(write_or_preservation_targets)
        if scope_excluded:
            # There is no proposed write to these rows. The persisted runtime
            # guard remains mandatory if their content changes in future.
            required.difference_update(scope_excluded)
            report["scope_exclusions"] = [
                {"url": url, "field": "international_fee", "source_check": "not_rechecked",
                 "reason": "No fee proposed; applicability guard retained"}
                for url in sorted(scope_excluded)
            ]
        if not required:
            reasons.append("No live validation targets")
        if any(is_intentionally_excluded_course_url(url) for url in required):
            reasons.append("Live validation targets include intentionally excluded course variants")
        checked = {}
        # Do not spend live-page budget on a proposal already rejected by pure
        # filter replay. This leaves the reserved validation slots available
        # for a later attempt that is actually eligible to be applied.
        if not reasons:
            for url in sorted(required):
                cached = self.validation_pages.get(url)
                # These are actual source documents fetched and verified by
                # this same bounded repair session, not historical snapshots.
                initial = self.initial.get(url) if guarded_fee_only else None
                if (not cached and initial and initial.get("classification") == "course"
                        and initial.get("_source_html")):
                    cached = initial
                    report.setdefault("reused_session_sources", []).append(url)
                initial_source = self.initial.get(url) or {}
                canonical = initial_source.get("canonical_url")
                # The initial fetch already verified the complete publisher
                # redirect chain and both-path robots policy. Re-read its final
                # official destination, not every navigation stub again.
                target = (
                    canonical if initial_source.get("classification") == "course"
                    and isinstance(canonical, str)
                    and official_url(canonical, self.ctx["scrape_url"], self.extra_hosts)
                    else url
                )
                checked[url] = cached or await self.fetch(target)
                if checked[url]["classification"] not in _FAILURES:
                    self.validation_pages[url] = checked[url]
                if checked[url]["classification"] != "course":
                    reasons.append(f"Live verification failed for {url}: {checked[url]['classification']}")
        if extraction.get("linked_fee_repair") is not None:
            from .linked_fee_repair import recover_fee
            fee_pages = {}
            async def fetch_fee(target):
                if target not in fee_pages:
                    fee_pages[target] = await self.fetch(target)
                return fee_pages[target].get("_source_html", "")
            outputs = []
            if extraction["linked_fee_repair"] is not True:
                reasons.append("Linked fee repair must be a validated boolean capability")
            else:
                for course_url, page in checked.items():
                    if page.get("classification") != "course":
                        continue
                    fee = await recover_fee(page.get("owned_html", ""), course_url,
                                            self.config, fetch_fee)
                    if fee:
                        outputs.append({"course_url": course_url, **fee})
                if len(outputs) < 2:
                    reasons.append("Linked fees require two course-owned links with published tuition")
            report["linked_fee_outputs"] = outputs
        # Audience-aware recipes are eligible only when live evidence contains
        # both audiences and each selector keeps its own panel ownership.
        audience_pages = [
            page.get("audience_evidence") for page in checked.values()
            if (page.get("audience_evidence") or {}).get("evidence")
        ]
        relevant_course_pages = [
            page for page in checked.values() if page.get("classification") == "course"
        ]
        audience_required = bool(
            extraction.get("audience_repair") or extraction.get("audience_recipe")
        )
        if (
            audience_required
            and relevant_course_pages
            and len(audience_pages) != len(relevant_course_pages)
        ):
            reasons.append(
                "Audience evidence missing for one or more checked course pages; needs review"
            )
            audience_proposals = []
        audience_proposals = []
        if audience_pages:
            from app.services.scraper.recipe_rules import build_audience_scoped_recipe_proposal
            for evidence in audience_pages:
                proposal = build_audience_scoped_recipe_proposal(evidence)
                audience_proposals.extend(proposal.get("proposals") or [])
                if proposal["status"] != "accepted":
                    reasons.append(f"Audience evidence needs review: {proposal.get('reason')}")
            # A recipe is university-wide, so every checked course must agree
            # on the same typed selector relationship.  Never let the first
            # proposal win when later pages publish a different intake year,
            # source, or selector semantics.
            if audience_proposals:
                def _audience_signature(item):
                    selectors = []
                    for row in item.get("selectors") or []:
                        container = str(row.get("container") or "")
                        if container.startswith("audience-selector-"):
                            # Positional fallback identities are not stable
                            # across independently rendered course pages.
                            return None
                        selectors.append((
                            container, str(row.get("option") or ""),
                            row.get("audience"),
                            tuple(row.get("intake_months") or ()),
                            row.get("intake_year"), row.get("source_url"),
                        ))
                    return (
                        tuple(sorted(selectors)),
                        tuple(item.get("intake_months") or ()),
                        tuple(item.get("source_urls") or ()),
                        (item.get("english") or {}).get("central_page"),
                    )
                signatures = {_audience_signature(item) for item in audience_proposals}
                if None in signatures or len(signatures) != 1:
                    reasons.append(
                        "Conflicting audience proposals across checked courses; needs review"
                    )
                    audience_proposals = []
            seen = {
                row.get("audience") for evidence in audience_pages
                for row in evidence.get("evidence", [])
            }
            if not {"domestic", "international"} <= seen:
                reasons.append("Unbalanced domestic/international live audience evidence")
        if extraction:
            from app.services.scraper.ai_extractor_run import apply_extraction_rules
            from app.services.scraper.ai_repair_agent import _normalise_repair_value
            for field, rule in (extraction.get("extraction_rules") or {}).items():
                outputs = 0
                for url, page in checked.items():
                    if page["classification"] != "course":
                        continue
                    full_result = apply_extraction_rules(page["html"], {field: rule}).get(field, (None, ""))
                    full = full_result[0]
                    # An explicitly guarded, blank-only exception is not a
                    # successful fill. Keep it unresolved; do not let it block
                    # evidenced fills for other qualifications. Unexpected
                    # loss of previously supported evidence still fails below.
                    known_excluded = any(
                        item.get("url") == url and item.get("scope_excluded")
                        and item.get("before") in (None, "")
                        for replay in (snapshot_validation or {}).get("reports") or []
                        if replay.get("field") == field
                        for item in replay.get("samples") or []
                    )
                    if (known_excluded and full is None
                            and full_result[1] == "ai_rule:fee_scope_unverified"):
                        report.setdefault("scope_exclusions", []).append({"url": url, "field": field})
                        continue
                    authority = field_authority_html(field, page["owned_html"])
                    # The guard needs the current course's identity, which is
                    # deliberately absent from a fee-only fragment. It already
                    # ran on the full page above; compare selector output from
                    # labelled course-owned evidence without stripping identity
                    # out from under the guard a second time.
                    authority_rule = {key: value for key, value in rule.items()
                                      if key != "evidence_guard"}
                    owned = apply_extraction_rules(authority, {field: authority_rule}).get(field, (None, ""))[0]
                    value = _normalise_repair_value(field, owned)
                    source_text = _sanitized_visible_document(authority).get_text(" ", strip=True).replace(",", "")
                    supported = value is not None and str(value).removesuffix(".0").lower() in source_text.lower()
                    if not supported or value != _normalise_repair_value(field, full):
                        reasons.append(f"{field}: output not supported by course-owned live content at {url}")
                        continue
                    outputs += 1
                    for item in (snapshot_validation or {}).get("reports") or []:
                        if item["field"] != field:
                            continue
                        for sample in item.get("samples") or []:
                            baseline = _normalise_repair_value(field, sample.get("before"))
                            if sample.get("url") == url and baseline is not None and baseline != value:
                                reasons.append(f"{field}: live rule changes populated baseline at {url}")
                if outputs < 2:
                    reasons.append(f"{field}: at least two positive live course outputs required")
        report["accepted"] = not reasons
        report["audience_proposals"] = audience_proposals
        report["status"] = (
            "accepted" if report["accepted"] else
            "blocked" if checked and all(page["classification"] in _FAILURES for page in checked.values())
            else "needs_review"
        )
        report["pages_checked"] = len(checked)
        return report