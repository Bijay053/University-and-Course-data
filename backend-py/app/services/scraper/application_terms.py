"""Course-owned entry-term selection shared by live verification and replay.

No university rules, calendar-year fee guessing, or cross-award URL rewriting.
"""
from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timezone
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup

_TERM_KEYS = {
    "term", "year", "entry", "session", "year-of-entry", "entry-year",
    "entry_year", "entryyear", "academic-year", "academic_year", "academicyear",
    "start-year", "start_year", "startyear", "intake", "intake-year", "intake_year",
}
_YEAR = re.compile(r"\b(20\d{2})(?:\s*[-/]\s*(?:20)?(\d{2}))?\b")
_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTH_PATTERN = "|".join(_MONTHS)
_DATED_MONTH = re.compile(rf"\b({_MONTH_PATTERN})\s+(20\d{{2}})\b", re.I)
_ISO = re.compile(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")
_START_LABEL = re.compile(r"^(?:start dates?|intakes?|starts|entry dates?)\s*:?\s*$", re.I)
_ENTRY_LABEL = re.compile(
    r"(?<![a-z])(?:year[-_\s]?of[-_\s]?entry|entry[-_\s]?year|academic[-_\s]?year|"
    r"start[-_\s]?year|intake[-_\s]?year|entry[-_\s]?term|study[-_\s]?term|term|session)(?![a-z])",
    re.I,
)


class TermConflict(ValueError):
    """The selected intake cannot be proved on one entry-term page."""


def academic_term(value):
    match = _YEAR.fullmatch(str(value or "").strip())
    if not match:
        return None
    year = int(match[1])
    if match[2] and int(match[2]) != (year + 1) % 100:
        return None
    return f"{year}-{match[2]}" if match[2] else str(year)


def _label_term(value):
    """Extract an academic term from a short control label like '2027/28 entry' or 'September 2027'."""
    s = str(value or "").strip()
    if not s or len(s) > 64:
        return None
    exact = academic_term(s)
    if exact:
        return exact
    matches = list(_YEAR.finditer(s))
    if len(matches) != 1:
        return None
    m = matches[0]
    year = int(m[1])
    if m[2] and int(m[2]) != (year + 1) % 100:
        return None
    return f"{year}-{m[2]}" if m[2] else str(year)


def url_term(url):
    terms = {academic_term(v) for k, v in parse_qsl(urlsplit(url).query)
             if k.lower() in _TERM_KEYS and academic_term(v)}
    if len(terms) > 1:
        raise TermConflict("conflicting_entry_terms")
    return next(iter(terms), None)


_PATH_TERM_RE = re.compile(r"/(20\d{2}(?:[-/]\d{2})?)(?=/|$)")
_SLUG_TERM_RE = re.compile(r"-(20\d{2}(?:-\d{2})?)$")


def _path_term(url):
    parts = urlsplit(url)
    path = (parts.path or "").rstrip("/")
    matches = _PATH_TERM_RE.findall(path)
    for raw in reversed(matches):
        t = academic_term(raw)
        if t:
            return t
    m_slug = _SLUG_TERM_RE.search(path)
    if m_slug:
        t = academic_term(m_slug.group(1))
        if t:
            return t
    return None


def _course_identity(url):
    parts = urlsplit(url)
    norm_path = _PATH_TERM_RE.sub("/<term>", parts.path.rstrip("/"))
    norm_path = _SLUG_TERM_RE.sub("-<term>", norm_path)
    return (parts.hostname, norm_path,
            sorted((k, v) for k, v in parse_qsl(parts.query) if k.lower() not in _TERM_KEYS))


def _dates(text):
    result = set()
    for match in _DATED_MONTH.finditer(text or ""):
        result.add(date(int(match[2]), _MONTHS[match[1].lower()], 1))
    for match in _ISO.finditer(text or ""):
        try:
            result.add(date(int(match[1]), int(match[2]), int(match[3])))
        except ValueError:
            continue
    return result


def start_dates(html):
    """Read only labelled course starts, never fee years or copyright dates."""
    soup = BeautifulSoup(html, "html.parser")
    for node in soup.select("nav,footer,[class*=related],script,style"):
        node.decompose()
    dates = set()
    for label in soup.find_all(["dt", "h2", "h3", "h4", "th", "label"]):
        if not _START_LABEL.fullmatch(label.get_text(" ", strip=True)):
            continue
        value = label.find_next_sibling()
        if value:
            dates.update(_dates(value.get_text(" ", strip=True)))
    for node in soup.select('[itemprop="startDate"]'):
        dates.update(_dates(node.get("content") or node.get_text(" ", strip=True)))
    return dates


def _next_intake_detail(values, evidence=(), *, today=None):
    """Return ``(target_date, has_explicit_date)`` for the staged intake."""
    today = today or datetime.now(timezone.utc).date()
    raw = values.get("intake_months") or []
    months = {i for name, i in _MONTHS.items()
              if any(re.search(rf"\b{name}\b", str(v), re.I) for v in raw)}
    explicit = set().union(*(_dates(str(v)) for v in raw)) if raw else set()
    dated = set()
    for item in evidence or ():
        if not isinstance(item, dict) or item.get("field_key") != "intake_months":
            continue
        if item.get("decision_status") in {"superseded", "rejected"} or item.get("selected") is False:
            continue
        dated.update(d for d in _dates(item.get("snippet") or item.get("raw_text") or "")
                     if d.month in months)
    candidates = explicit or dated
    future = [d for d in candidates
              if date(d.year, d.month, calendar.monthrange(d.year, d.month)[1]) >= today]
    if candidates:
        if not future:
            raise TermConflict("staged_intake_is_past")
        return min(future), True
    if not months:
        raise TermConflict("dated_intake_unconfirmed")
    return min(date(today.year + (month < today.month), month, 1) for month in months), False


def next_intake(values, evidence=(), *, today=None):
    """Prefer preserved dated intake evidence; month-only rows use the next month."""
    return _next_intake_detail(values, evidence, today=today)[0]


def term_context(html, url):
    """Return offered same-course term URLs and the visibly selected term."""
    soup = BeautifulSoup(html, "html.parser")
    variants = {}
    selected = set()
    has_selector = False
    for node in soup.select("input[type=radio], select option, a[href], button[data-href], button[data-url], [data-term], [data-year]"):
        owner = node.parent if node.name == "option" else node
        owner_id = " ".join(str(owner.get(k) or "") for k in ("id", "name", "aria-label", "class"))
        label = soup.find("label", attrs={"for": owner.get("id")}) if owner.get("id") else None
        is_selector = bool(_ENTRY_LABEL.search(owner_id + " " + (label.get_text(" ", strip=True) if label else "")))
        raw = (
            node.get("href") if node.name == "a"
            else (node.get("data-href") or node.get("data-url") or node.get("value"))
        )
        raw = str(raw or "").strip()
        raw_is_url = bool(raw) and (
            node.name == "a"
            or raw.startswith(("http://", "https://", "/", "?"))
            or "?" in raw
        )
        target = urljoin(url, raw) if raw_is_url else url
        term = (url_term(target) or _path_term(target)) if raw_is_url else None
        if node.name == "option" and is_selector and not term:
            term = _label_term(node.get_text(" ", strip=True)) or _label_term(raw)
            if term and owner.get("name") and owner.get("name").lower() in _TERM_KEYS:
                parts = urlsplit(url)
                pairs = [(k, v) for k, v in parse_qsl(parts.query)
                         if k.lower() != owner["name"].lower()]
                target = urlunsplit(parts._replace(query=urlencode(pairs + [(owner["name"], raw or term)])))
        if not term or _course_identity(target) != _course_identity(url):
            continue
        # URL-bearing term radios/tabs/links need no provider-specific selector ID.
        has_selector = True
        variants.setdefault(term, set()).add(target.split("#", 1)[0])
        if (
            node.has_attr("checked")
            or node.has_attr("selected")
            or str(node.get("aria-selected") or "").lower() == "true"
            or str(node.get("aria-current") or "").lower() in {"page", "true"}
        ):
            selected.add(term)
    requested = url_term(url) or _path_term(url)
    if requested:
        has_selector = True
        if selected and selected != {requested}:
            raise TermConflict("entry_term_redirect_conflict")
        selected.add(requested)
    if len(selected) > 1:
        raise TermConflict("conflicting_selected_entry_terms")
    return {
        "offered": variants, "selected": next(iter(selected), None),
        "has_terms": has_selector, "starts": start_dates(html),
    }


def _term_covers_intakes(context, target, values, *, has_explicit_date: bool = True):
    """True when the term page lists the target intake (and all staged months)."""
    starts = context["starts"]
    if not starts:
        return False
    raw = values.get("intake_months") or []
    staged_months = {i for name, i in _MONTHS.items()
                     if any(re.search(rf"\b{name}\b", str(v), re.I) for v in raw)}
    if staged_months and not staged_months.issubset({d.month for d in starts}):
        return False
    if has_explicit_date:
        return any((d.year, d.month) == (target.year, target.month) for d in starts)
    return any((d.year, d.month) == (target.year, target.month) for d in starts) or any(
        d >= target for d in starts
    )


def _has_explicit_intake_dates(values, evidence=()):
    raw = values.get("intake_months") or []
    if any(_dates(str(v)) for v in raw):
        return True
    months = {i for name, i in _MONTHS.items()
              if any(re.search(rf"\b{name}\b", str(v), re.I) for v in raw)}
    for item in evidence or ():
        if not isinstance(item, dict) or item.get("field_key") != "intake_months":
            continue
        if item.get("decision_status") in {"superseded", "rejected"} or item.get("selected") is False:
            continue
        if any(d.month in months for d in _dates(item.get("snippet") or item.get("raw_text") or "")):
            return True
    return False


def validate_term(html, url, values, evidence=(), *, today=None):
    """Validate entry-term consistency; auto-select latest offered term when multiple
    entry terms are listed without a pre-selected control, and hold only on genuine
    fee/intake/redirect conflicts."""
    context = term_context(html, url)
    if not context["has_terms"]:
        return context
    explicit_selected = context["selected"]
    term = explicit_selected
    if not term:
        if context["offered"]:
            term = max(context["offered"].keys(), key=lambda t: (int(t[:4]), t))
            context["selected"] = term
        else:
            return context
    try:
        target = next_intake(values, evidence, today=today)
    except TermConflict as exc:
        if str(exc) == "dated_intake_unconfirmed":
            # Missing or undated intake is non-blocking TBC under the TBC policy.
            context["intake_tbc"] = True
            target = None
        else:
            raise
    if target is not None:
        explicit = _has_explicit_intake_dates(values, evidence)
        if context["starts"] and not _term_covers_intakes(context, target, values, has_explicit_date=explicit):
            if not values.get("intake_months"):
                context["intake_tbc"] = True
            else:
                raise TermConflict("fee_intake_term_conflict")
    fee_year = values.get("fee_year")
    if fee_year is not None:
        fy_str = str(fee_year).removesuffix(".0")
        term_year = term[:4]
        # Permanent year-suffixed CMS slugs (e.g. -2024 or -2021) can carry a
        # current/upcoming fee_year (e.g. 2027) on the live page; only treat as
        # a term conflict when the page's term is current/upcoming and disagrees
        # with fee_year, or when fee_year is not actually confirmed on the page.
        _is_past_slug_with_current_fee = (
            term_year.isdigit()
            and fy_str.isdigit()
            and int(term_year) < (today or date.today()).year
            and int(fy_str) >= (today or date.today()).year
            and fy_str in (html or "")
        )
        if fy_str != term_year and not _is_past_slug_with_current_fee:
            raise TermConflict("fee_year_term_conflict")
    elif explicit_selected and values.get("international_fee") is not None:
        raise TermConflict("fee_year_term_conflict")
    if target is not None:
        context["target"] = target
    return context


async def select_term_source(html, url, values, evidence, read, *, today=None):
    """Bounded access-checked reads of advertised same-course term variants."""
    context = term_context(html, url)
    if not context["has_terms"]:
        return html, url, context
    try:
        target = next_intake(values, evidence, today=today)
    except TermConflict as exc:
        if str(exc) == "dated_intake_unconfirmed":
            # Missing or undated intake is non-blocking TBC: select the latest offered term.
            latest_html, latest_url, latest_ctx = await select_latest_term_source(html, url, read)
            latest_ctx["intake_tbc"] = True
            return latest_html, latest_url, latest_ctx
        raise
    explicit = _has_explicit_intake_dates(values, evidence)
    if context["selected"] and _term_covers_intakes(context, target, values, has_explicit_date=explicit):
        # When staged intakes are month-only (not pinned to an older year) and a newer
        # entry term is advertised, prefer the latest term if it also covers those intakes.
        if not explicit and context["offered"] and len(context["offered"]) <= 4:
            for newer_term, urls in sorted(context["offered"].items(), reverse=True):
                if newer_term <= context["selected"] or len(urls) != 1:
                    continue
                target_url = next(iter(urls))
                if target_url.rstrip("/") == url.rstrip("/"):
                    continue
                raw, resolved, _ = await read(target_url)
                if _course_identity(resolved) != _course_identity(url):
                    continue
                cand_html = raw.decode("utf-8", errors="replace")
                cand_ctx = term_context(cand_html, resolved)
                if cand_ctx["selected"] == newer_term and _term_covers_intakes(cand_ctx, target, values, has_explicit_date=False):
                    return cand_html, resolved, cand_ctx
        return html, url, context
    if len(context["offered"]) > 4:
        raise TermConflict("entry_term_probe_limit")
    matches = []
    for term, urls in sorted(context["offered"].items()):
        if len(urls) != 1:
            raise TermConflict("ambiguous_entry_term_url")
        target_url = next(iter(urls))
        if target_url.rstrip("/") == url.rstrip("/"):
            continue
        raw, resolved, _ = await read(target_url)
        if _course_identity(resolved) != _course_identity(url):
            raise TermConflict("entry_term_course_redirect")
        candidate = raw.decode("utf-8", errors="replace")
        candidate_context = term_context(candidate, resolved)
        if candidate_context["selected"] != term:
            raise TermConflict("entry_term_redirect_conflict")
        if _term_covers_intakes(candidate_context, target, values, has_explicit_date=explicit):
            matches.append((candidate, resolved, candidate_context))
    if not matches:
        raise TermConflict("fee_intake_term_conflict")
    if len(matches) > 1:
        # Pick the latest term with published details rather than holding multi-intake courses.
        matches.sort(
            key=lambda m: (int((m[2].get("selected") or "0000")[:4]), m[2].get("selected") or ""),
            reverse=True,
        )
    return matches[0]


async def select_latest_term_source(html, url, read):
    """Select the latest advertised same-course entry term (e.g. 2027-28 over 2026-27)."""
    context = term_context(html, url)
    if not context["has_terms"] or not context["offered"]:
        return html, url, context
    latest_term = max(context["offered"].keys(), key=lambda t: (int(t[:4]), t))
    if context["selected"] == latest_term:
        return html, url, context
    urls = context["offered"].get(latest_term) or set()
    if len(urls) != 1:
        raise TermConflict("ambiguous_entry_term_url")
    target_url = next(iter(urls))
    if target_url.rstrip("/") == url.rstrip("/"):
        return html, url, context
    raw, resolved, _ = await read(target_url)
    if _course_identity(resolved) != _course_identity(url):
        raise TermConflict("entry_term_course_redirect")
    candidate = raw.decode("utf-8", errors="replace")
    candidate_context = term_context(candidate, resolved)
    if candidate_context["selected"] != latest_term:
        raise TermConflict("entry_term_redirect_conflict")
    return candidate, resolved, candidate_context


async def select_latest_term_source_safe(html, url, read):
    """Best-effort latest-term upgrade for general scraping; falls back to current page."""
    try:
        context = term_context(html, url)
    except TermConflict:
        return html, url, {"offered": {}, "selected": None, "has_terms": False, "starts": set()}
    if not context["has_terms"] or not context["offered"]:
        return html, url, context
    # Try offered terms from latest to oldest; only switch when a later term succeeds.
    ordered_terms = sorted(context["offered"].keys(), key=lambda t: (int(t[:4]), t), reverse=True)
    for term in ordered_terms:
        if context["selected"] == term:
            return html, url, context
        urls = context["offered"].get(term) or set()
        if len(urls) != 1:
            continue
        target_url = next(iter(urls))
        if target_url.rstrip("/") == url.rstrip("/"):
            return html, url, context
        try:
            raw, resolved, _ = await read(target_url)
            if not raw or _course_identity(resolved) != _course_identity(url):
                continue
            cand_html = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            if len(cand_html.strip()) < 200:
                continue
            cand_ctx = term_context(cand_html, resolved)
            if cand_ctx["selected"] and cand_ctx["selected"] != term:
                continue
            cand_ctx["selected"] = cand_ctx["selected"] or term
            return cand_html, resolved, cand_ctx
        except Exception:
            continue
    return html, url, context
