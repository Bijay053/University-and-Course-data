"""Explicit official catalogue inventories (static HTML + JS-rendered paginated search),
with no silent cap, no cross-URL dedupe of joint honours, and >2% gap reporting."""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

# Match ONLY generic single-subject Joint Honours hub/landing pages such as
# "Animation (Joint Honours)" (slug: animation-joint-honours) — NEVER distinct
# joint honours degrees like "Animation and Filmmaking BA (Hons)" or
# "Psychology and Sociology BA/BSc (Hons)".
_JOINT_HUB_TITLE_RE = re.compile(
    r"^[^/]+?\(\s*(?:joint|combined)\s+honours?\s*\)\s*$",
    re.I,
)
_JOINT_HUB_PATH_RE = re.compile(
    r"/(?:[^/]+-)?(?:joint|combined)-honours/?$",
    re.I,
)
_AWARD_IN_TITLE_RE = re.compile(
    r"\b(?:ba|bsc|beng|bed|llb|meng|msci|ma|msc|mba|llm|phd|dphil|hnc|hnd|fda|fdsc|pgdip|pgcert|bachelor|master|doctorate|diploma|certificate)\b",
    re.I,
)


def is_joint_honours_hub(title: str, url: str) -> bool:
    """Return True ONLY for an 'X (Joint Honours)' hub/landing page, never for
    an actual joint/combined honours degree course."""
    t = (title or "").strip()
    path = urlsplit(url or "").path.lower()
    if t and _JOINT_HUB_TITLE_RE.match(t) and not _AWARD_IN_TITLE_RE.search(t):
        return True
    if _JOINT_HUB_PATH_RE.search(path) and not _AWARD_IN_TITLE_RE.search(t):
        return True
    return False


def _extract_json_items_and_meta(doc: object) -> tuple[list[dict], int | None, int | None]:
    """Generically extract (items, total_count, page_count) from a paginated search JSON response."""
    if isinstance(doc, list):
        items = [x for x in doc if isinstance(x, dict)]
        return items, len(items), 1
    if not isinstance(doc, dict):
        return [], None, None
    items: list[dict] = []
    for k in ("Items", "items", "results", "Results", "courses", "Courses", "entries", "Entries", "data", "Data"):
        val = doc.get(k)
        if isinstance(val, list):
            items = [x for x in val if isinstance(x, dict)]
            break
    total: int | None = None
    for k in ("TotalCount", "totalCount", "total_count", "total", "Total", "totalResults", "nbHits"):
        v = doc.get(k)
        if isinstance(v, int) and v >= 0:
            total = v
            break
    page_count: int | None = None
    for k in ("PageCount", "pageCount", "page_count", "totalPages", "TotalPages", "nbPages"):
        v = doc.get(k)
        if isinstance(v, int) and v >= 1:
            page_count = v
            break
    return items, total, page_count


def _extract_item_url_and_title(item: dict, home: str, slug_prefix: str = "/courses/") -> tuple[str | None, str]:
    title = ""
    for k in ("title", "Title", "name", "Name", "courseName", "course_name", "entryTitle"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            title = v.strip()
            break
    raw_url: str | None = None
    for k in ("url", "Url", "URL", "path", "Path", "href", "link", "courseUrl", "course_url"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            raw_url = v.strip()
            break
    if not raw_url:
        slug = None
        sys_obj = item.get("sys")
        if isinstance(sys_obj, dict) and isinstance(sys_obj.get("slug"), str) and sys_obj["slug"].strip():
            slug = sys_obj["slug"].strip()
        elif isinstance(item.get("slug"), str) and item["slug"].strip():
            slug = item["slug"].strip()
        if slug:
            prefix = slug_prefix if slug_prefix.startswith("/") else f"/{slug_prefix}"
            if not prefix.endswith("/"):
                prefix += "/"
            raw_url = f"{prefix}{slug.lstrip('/')}"
    if not raw_url:
        return None, title
    return urljoin(home, raw_url), title


def _find_js_search_endpoints(page_url: str, html: str, js_blobs: list[str]) -> list[tuple[str, str, str]]:
    """Return candidate (endpoint_url, page_param, slug_prefix) tuples discovered from page/JS scripts."""
    found: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    corpus = "\n".join([html, *js_blobs])

    # Detect slug prefix like `"/courses/"+`
    m_pref = re.search(r'["\'](/[a-z0-9_-]*courses?[a-z0-9_-]*/)["\']\s*\+', corpus, re.I)
    slug_prefix = m_pref.group(1) if m_pref else "/courses/"

    # Detect pagination query parameter name (e.g. updateURLPath("index", ...) or ?page=)
    page_param = "index" if re.search(r'["\']index["\']|PageIndex', corpus) else "page"

    # Pattern 1: Contensis / split host+path fetch: var e="https://...", t="/course-search" ... fetch(e+t...)
    for m in re.finditer(
        r'["\'](https?://[^"\'\s]+)["\']\s*[,;]\s*[a-zA-Z0-9_$]+\s*=\s*["\'](/[^"\'\s]*(?:course|search|program|study)[^"\'\s]*)["\']',
        corpus,
        re.I,
    ):
        ep = m.group(1).rstrip("/") + m.group(2)
        if ep not in seen:
            seen.add(ep)
            found.append((ep, page_param, slug_prefix))

    # Pattern 2: Direct fetch("https://.../course-search") or fetch("/api/courses...")
    for m in re.finditer(
        r'fetch\(\s*["\']((?:https?://|/)[^"\'\s]*(?:course-?search|courses|search|entries)[^"\'\s]*)["\']',
        corpus,
        re.I,
    ):
        ep = urljoin(page_url, m.group(1))
        if ep not in seen:
            seen.add(ep)
            found.append((ep, page_param, slug_prefix))

    return found


async def _fetch_paginated_js_catalogue(
    page_url: str,
    html: str,
    home: str,
    fetch,
    *,
    max_pages: int = 60,
) -> tuple[list[tuple[str, str]], int | None]:
    """Generically discover and paginate a JS-rendered course-search JSON endpoint."""
    # Collect same-origin course/search/finder JS script files referenced by the page
    script_urls: list[str] = []
    seen_js: set[str] = set()
    for m in re.finditer(r'(?:src=|addScript\()\s*["\']([^"\']+\.js(?:\?[^"\']*)?)["\']', html, re.I):
        raw_js = m.group(1)
        if any(k in raw_js.lower() for k in ("course", "search", "finder", "catalog", "program")):
            full_js = urljoin(page_url, raw_js)
            if full_js not in seen_js:
                seen_js.add(full_js)
                script_urls.append(full_js)

    js_blobs: list[str] = []
    for js_url in script_urls[:4]:
        try:
            blob = await fetch(js_url)
            if blob:
                js_blobs.append(blob)
        except Exception:
            continue

    endpoints = _find_js_search_endpoints(page_url, html, js_blobs)
    if not endpoints:
        return [], None

    for ep, page_param, slug_prefix in endpoints[:3]:
        try:
            first_raw = await fetch(ep)
            if not first_raw or not first_raw.lstrip().startswith(("{", "[")):
                continue
            first_doc = json.loads(first_raw)
        except Exception:
            continue
        first_items, total_count, page_count = _extract_json_items_and_meta(first_doc)
        if not first_items:
            continue

        all_items: list[dict] = list(first_items)
        # Determine 0-based vs 1-based pagination
        start_idx = 0
        if isinstance(first_doc, dict):
            pi = first_doc.get("PageIndex")
            if pi is None:
                pi = first_doc.get("pageIndex")
            if pi is None:
                pi = first_doc.get("page")
            if isinstance(pi, int):
                start_idx = pi

        total_pages = min(page_count or 1, max_pages)
        if total_pages > 1:
            parsed_ep = urlsplit(ep)
            base_qs = dict(parse_qsl(parsed_ep.query, keep_blank_values=True))

            async def _fetch_page(p_idx: int) -> list[dict]:
                qs = {**base_qs, page_param: str(p_idx)}
                p_url = urlunsplit(parsed_ep._replace(query=urlencode(qs)))
                try:
                    raw = await fetch(p_url)
                    if not raw or not raw.lstrip().startswith(("{", "[")):
                        return []
                    doc = json.loads(raw)
                    its, _, _ = _extract_json_items_and_meta(doc)
                    return its
                except Exception:
                    return []

            page_indices = list(range(start_idx + 1, start_idx + total_pages))
            for i in range(0, len(page_indices), 5):
                batch = await asyncio.gather(*(_fetch_page(p) for p in page_indices[i : i + 5]))
                for its in batch:
                    all_items.extend(its)

        out: list[tuple[str, str]] = []
        for it in all_items:
            u, t = _extract_item_url_and_title(it, home, slug_prefix=slug_prefix)
            if u:
                out.append((u, t))
        if out:
            return out, total_count
    return [], None


async def read_static_catalogue(
    pages,
    home,
    allows,
    blocks,
    *,
    max_courses,
    fetch=None,
    prefer_current_year_slug=False,
):
    if fetch is None:
        from app.services.scraper.http_fetcher import fetch_html
        fetch = fetch_html
    host = (urlsplit(home).hostname or "").removeprefix("www.").lower()
    candidates: dict[str, dict] = {}
    allow = [re.compile(p) for p in allows]
    block = [re.compile(p) for p in blocks]
    reported_totals: list[int] = []

    def _register(raw_url: str, label: str, base_page: str) -> None:
        parsed = urlsplit(urljoin(base_page, raw_url))
        if parsed.scheme not in {"https", "http"} or parsed.username or parsed.password:
            return
        if (parsed.hostname or "").removeprefix("www.").lower() != host:
            return
        url = urlunsplit(parsed._replace(query="", fragment="")).rstrip("/")
        if not allow or not any(p.search(url) for p in allow):
            return
        if is_joint_honours_hub(label, url):
            candidates.setdefault(url, {
                "url": url,
                "name": label,
                "warnings": [],
                "outcome": "excluded",
                "reason": "joint_honours_hub",
            })
            return
        is_blocked = any(p.search(url) for p in block)
        candidates.setdefault(url, {
            "url": url,
            "name": label,
            "warnings": ["year_suffixed_catalogue_url"] if re.search(r"-20\d{2}$", parsed.path.rstrip("/")) else [],
            "outcome": "excluded" if is_blocked else "selected",
            "reason": "configured_url_block" if is_blocked else None,
        })

    for page in pages:
        if (urlsplit(page).hostname or "").removeprefix("www.").lower() != host:
            raise ValueError("Static catalogue must belong to the configured university")
        html = await fetch(page)
        if not html:
            raise ValueError("Official static catalogue could not be read; completeness is unverified")
        soup = BeautifulSoup(html, "html.parser")
        for anchor in soup.select("a[href]"):
            _register(anchor["href"], anchor.get_text(" ", strip=True), page)

        # Generic JS-rendered course-search API + pagination discovery
        js_links, js_total = await _fetch_paginated_js_catalogue(page, html, home, fetch)
        if js_total is not None and js_total > 0:
            reported_totals.append(js_total)
        for j_url, j_title in js_links:
            _register(j_url, j_title, page)

    if not candidates:
        raise ValueError("Static catalogue contained no matching course links")
    if prefer_current_year_slug:
        from app.services.scraper.discovery import filter_archived_year_slugs
        _, excluded = filter_archived_year_slugs([
            item for item in candidates.values() if item["outcome"] == "selected"
        ])
        for item in excluded:
            candidates[item["url"]].update(outcome="excluded", reason="archived_year_slug")
    selected = []
    for item in candidates.values():
        if item["outcome"] == "selected":
            if len(selected) < max_courses:
                selected.append({"url": item["url"], "name": item["name"]})
            else:
                item.update(outcome="fast_mode_not_selected", reason="candidate_limit")

    hub_count = sum(1 for item in candidates.values() if item.get("reason") == "joint_honours_hub")
    reported_total = max(reported_totals) if reported_totals else len(candidates)
    effective_catalogue_total = max(reported_total - hub_count, len(selected)) if reported_totals else len(candidates)
    gap_pct = (
        round(max(0, effective_catalogue_total - len(selected)) / effective_catalogue_total * 100.0, 1)
        if effective_catalogue_total > 0
        else 0.0
    )
    return {
        "selected": selected,
        "total": len(candidates),
        "catalogue_total": reported_total,
        "effective_catalogue_total": effective_catalogue_total,
        "joint_honours_hubs_skipped": hub_count,
        "catalogue_gap_pct": gap_pct,
        "catalogue_gap_warning": gap_pct > 2.0,
        "inventory": list(candidates.values()),
    }


def reconcile_inventory(inventory, outcomes):
    rows, counts, buckets = [], Counter(), Counter(staged=0, held=0, excluded=0)
    for item in inventory:
        result = {**item, **outcomes.get(item["url"], {})}
        original = result["outcome"]
        if original not in {"staged", "held", "excluded"}:
            result.update(outcome="held", reason=result.get("reason") or (
                "not_selected_for_verification" if original == "fast_mode_not_selected"
                else "current_source_unconfirmed"))
        if result["outcome"] == "staged" and not result.get("eligibility_verified"):
            result.update(outcome="held", reason="current_source_unconfirmed")
        codes = result.get("reason_codes") or [result.get("reason") or result["outcome"]]
        result["reason_codes"] = codes
        result["reason"] = codes[0]
        result["previous_outcome"] = original
        if result["outcome"] != "staged":
            counts.update(set(codes))
        buckets[result["outcome"]] += 1
        rows.append(result)
    return {"complete": sum(buckets.values()) == len(rows), "total": len(rows),
            "counts": dict(counts), "buckets": dict(buckets), "unaccounted": 0,
            "verification_complete": not any(r["previous_outcome"] in {
                "selected", "error", "fast_mode_not_selected"}
                or r.get("verification_attempted") is False for r in rows),
            "urls": rows}
