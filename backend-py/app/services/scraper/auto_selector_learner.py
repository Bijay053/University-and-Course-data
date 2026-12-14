"""Deterministic first-run DOM selector learner (`auto-config`).

Samples the first few fetched course pages of an unconfigured university,
infers repeatable, low-complexity CSS selectors for core course fields,
validates them through `ai_extractor_run.apply_extraction_rules`, and
persists them into `university.scrape_config["auto_config"]["extraction_rules"]`.

Zero LLM cost, zero extra HTTP requests, and 100% university-agnostic:
learned selectors run as Stage 0 inside `extract_course()` and fall back
cleanly to generic structured/text extractors whenever a page layout varies.
"""
from __future__ import annotations

import logging
import re
from collections import Counter
from typing import Any

from bs4 import BeautifulSoup, Tag

from app.services.scraper.ai_extractor_run import apply_extraction_rules

log = logging.getLogger(__name__)

_FEE_VAL_RE = re.compile(r"(?:£|€|\$|GBP|AUD|USD|CAD|NZD|EUR)\s*\d[\d,]{2,6}", re.I)
_IELTS_VAL_RE = re.compile(r"\bielts\b[^.\n]{0,60}\b[4-9](?:\.[05])?\b", re.I)
_DURATION_VAL_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:years?|yrs?|months?|semesters?|trimesters?)\b", re.I)
_INTAKE_VAL_RE = re.compile(
    r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\b",
    re.I,
)
_LOCATION_JUNK_RE = re.compile(
    r"\b(?:apply|enquire|cookie|privacy|copyright|http|www\.|select|choose|menu|search)\b",
    re.I,
)
_VOLATILE_CLASS_RE = re.compile(r"(?:^js-|^is-|^has-|\d{4,}|__[a-z0-9]{5,}|css-[a-z0-9]{5,})", re.I)

_FIELD_VALIDATORS: dict[str, tuple[str, Any]] = {
    "course_name": ("text", lambda v: bool(v and 4 <= len(v) <= 140 and "\n" not in v)),
    "international_fee": ("currency", lambda v: bool(v and _FEE_VAL_RE.search(v))),
    "ielts_overall": ("number", lambda v: bool(v and _IELTS_VAL_RE.search(v))),
    "duration": ("text", lambda v: bool(v and len(v) <= 100 and _DURATION_VAL_RE.search(v))),
    "course_location": (
        "text",
        lambda v: bool(v and 2 <= len(v) <= 90 and not _LOCATION_JUNK_RE.search(v)),
    ),
    "intake_months": ("month_list", lambda v: bool(v and len(v) <= 120 and _INTAKE_VAL_RE.search(v))),
}

_FIELD_HINT_RE: dict[str, re.Pattern[str]] = {
    "course_name": re.compile(r"title|heading|course[-_]?name|hero", re.I),
    "international_fee": re.compile(r"fee|tuition|cost|price|international", re.I),
    "ielts_overall": re.compile(r"ielts|english|language|entry", re.I),
    "duration": re.compile(r"duration|length|study[-_]?time", re.I),
    "course_location": re.compile(r"location|campus|venue|where", re.I),
    "intake_months": re.compile(r"intake|start[-_]?date|entry[-_]?date|commence", re.I),
}


def _stable_selector_for_tag(tag: Tag) -> str | None:
    """Build a short, stable, non-volatile CSS selector (<= 1 combinator) for `tag`."""
    if not tag or not tag.name or tag.name in ("html", "body", "script", "style", "nav", "footer", "header"):
        return None
    for attr in ("data-testid", "itemprop", "data-field"):
        val = (tag.get(attr) or "").strip() if isinstance(tag.get(attr), str) else ""
        if val and re.fullmatch(r"[A-Za-z0-9_.:-]{2,60}", val):
            return f'{tag.name}[{attr}="{val}"]'
    classes = [
        c.strip()
        for c in (tag.get("class") or [])
        if isinstance(c, str)
        and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,48}", c.strip())
        and not _VOLATILE_CLASS_RE.search(c.strip())
    ]
    if classes:
        return f"{tag.name}.{classes[0]}"
    if tag.name == "h1":
        parent = tag.parent if isinstance(tag.parent, Tag) else None
        if parent and parent.name in ("main", "article", "section", "header"):
            return f"{parent.name} h1"
        return "h1"
    return None


def _candidate_selectors_in_page(html: str, field: str) -> set[str]:
    """Return candidate CSS selectors in one HTML page that yield a valid value for `field`."""
    soup = BeautifulSoup(html or "", "html.parser")
    for chrome in soup.select("script, style, noscript, nav, footer"):
        chrome.decompose()
    _, validator = _FIELD_VALIDATORS[field]
    hint_re = _FIELD_HINT_RE[field]
    found: set[str] = set()

    if field == "course_name":
        for h1 in soup.find_all("h1")[:3]:
            txt = re.sub(r"\s+", " ", h1.get_text(" ", strip=True)).strip()
            if validator(txt):
                sel = _stable_selector_for_tag(h1)
                if sel:
                    found.add(sel)
        return found

    for tag in soup.find_all(["dd", "td", "p", "span", "div", "li", "section"]):
        # Only inspect leaf-ish containers so we never pick a whole-page wrapper.
        txt = re.sub(r"\s+", " ", tag.get_text(" ", strip=True)).strip()
        if not txt or len(txt) > 220:
            continue
        attr_blob = " ".join(
            str(tag.get(k) or "") for k in ("id", "class", "data-testid", "itemprop", "data-field")
        )
        if not hint_re.search(attr_blob):
            continue
        if not validator(txt):
            continue
        sel = _stable_selector_for_tag(tag)
        if sel:
            found.add(sel)
    return found


def learn_domain_selectors(
    sample_pages: list[tuple[str, str]],
    *,
    min_hits: int = 2,
    min_ratio: float = 0.6,
) -> dict[str, dict[str, Any]]:
    """Infer and validate repeatable domain CSS selectors from 2-5 sample course pages.

    Returns an `extraction_rules` dict ready for `apply_extraction_rules` and
    persistence under `university.scrape_config["auto_config"]["extraction_rules"]`.
    """
    usable = [(u, h) for (u, h) in (sample_pages or []) if h and len(h) >= 200][:5]
    if len(usable) < min_hits:
        return {}

    learned: dict[str, dict[str, Any]] = {}
    for field, (transform, _) in _FIELD_VALIDATORS.items():
        counter: Counter[str] = Counter()
        for _, html in usable:
            for sel in _candidate_selectors_in_page(html, field):
                counter[sel] += 1

        if not counter:
            continue

        # Prefer selectors that hit the most sample pages, breaking ties by specificity.
        ranked = sorted(
            counter.items(),
            key=lambda kv: (-kv[1], 0 if "[" in kv[0] else 1, len(kv[0])),
        )
        for sel, hits in ranked:
            if hits < min_hits or (hits / len(usable)) < min_ratio:
                continue
            rule = {"css": sel, "transform": transform}
            # Validate through the real Stage-0 runner to ensure clean extraction.
            verified_hits = 0
            for _, html in usable:
                res = apply_extraction_rules(html, {field: rule})
                val, _ = res.get(field, (None, ""))
                if val not in (None, "", []):
                    verified_hits += 1
            if verified_hits >= min_hits and (verified_hits / len(usable)) >= min_ratio:
                learned[field] = {
                    "css": sel,
                    "transform": transform,
                    "_learned_by": "auto_selector_learner",
                    "_sample_hits": verified_hits,
                    "_sample_size": len(usable),
                }
                break

    return learned


async def persist_learned_selectors(
    db,
    university_id: int,
    learned_rules: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Merge newly learned selectors into `university.scrape_config['auto_config']['extraction_rules']`
    without overwriting any existing rules."""
    if not learned_rules:
        return {}
    from app.models import University

    uni = await db.get(University, university_id)
    if uni is None:
        return {}
    sc = dict(uni.scrape_config or {})
    ac = dict(sc.get("auto_config") or {})
    existing = dict(ac.get("extraction_rules") or {})
    merged = dict(existing)
    added = 0
    for field, rule in learned_rules.items():
        if field not in merged:
            merged[field] = rule
            added += 1
    if added == 0:
        return merged
    ac["extraction_rules"] = merged
    ac["_auto_generated"] = True
    sc["auto_config"] = ac
    uni.scrape_config = sc
    await db.commit()
    log.info(
        "[AUTO-CONFIG] Learned & persisted %d domain selector(s) for uni_id=%s: %s",
        added,
        university_id,
        sorted(learned_rules.keys()),
    )
    return merged
