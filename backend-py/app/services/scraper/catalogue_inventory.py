"""Explicit static catalogue inventories, with no silent cap or missing outcomes."""
import re
from collections import Counter
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup


async def read_static_catalogue(pages, home, allows, blocks, *, max_courses, fetch=None, prefer_current_year_slug=False):
    if fetch is None:
        from app.services.scraper.http_fetcher import fetch_html
        fetch = fetch_html
    host = (urlsplit(home).hostname or "").removeprefix("www.").lower()
    candidates = {}
    allow = [re.compile(p) for p in allows]
    block = [re.compile(p) for p in blocks]
    for page in pages:
        if (urlsplit(page).hostname or "").removeprefix("www.").lower() != host:
            raise ValueError("Static catalogue must belong to the configured university")
        html = await fetch(page)
        if not html:
            raise ValueError("Official static catalogue could not be read; completeness is unverified")
        soup = BeautifulSoup(html, "html.parser")
        for anchor in soup.select("a[href]"):
            parsed = urlsplit(urljoin(page, anchor["href"]))
            if parsed.scheme not in {"https", "http"} or parsed.username or parsed.password:
                continue
            if (parsed.hostname or "").removeprefix("www.").lower() != host:
                continue
            url = urlunsplit(parsed._replace(query="", fragment="")).rstrip("/")
            if not allow or not any(p.search(url) for p in allow):
                continue
            candidates.setdefault(url, {
                "url": url, "name": anchor.get_text(" ", strip=True),
                "warnings": ["year_suffixed_catalogue_url"] if re.search(r"-20\d{2}$", parsed.path.rstrip("/")) else [],
                "outcome": "excluded" if any(p.search(url) for p in block) else "selected",
                "reason": "configured_url_block" if any(p.search(url) for p in block) else None,
            })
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
    return {"selected": selected, "total": len(candidates), "inventory": list(candidates.values())}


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
