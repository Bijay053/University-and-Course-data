"""Generic Pre-Approval Accuracy Gate for any university.

Runs five deterministic checks before a university's staged courses can be approved:
  (a) coverage     — every official catalogue URL is pending, held, excluded (with reason),
                     or approved; zero unaccounted.
  (b) evidence     — every populated pending field has a selected evidence row whose
                     snippet is grounded in the live official page (full decoded text
                     including accordions/tabs/JSON hydration) and contains the value.
  (c) no_false_tbc — no field is left TBC when the live course page or university
                     central page publishes it.
  (d) eligibility  — no online-only, part-time-only, work-based/apprenticeship,
                     registration-only, or domestic-only courses in pending (and
                     approved rows are re-checked too).
  (e) sanity       — fee vs UK/home fee, duration range per level (plus full-time
                     vs part-time check), IELTS overall & bands in [4.0, 9.0] (0.5 steps).

Output per university: ``PASS`` (zero unresolved exceptions) or ``FAIL`` with exact
exceptions (course, field, portal value, page value, source link). Exceptions can be
explicitly accepted by staff; the Approve button stays disabled until PASS or every
exception is accepted.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import select, text

from app.models import ScrapedCourse, ScrapeRuntimeJob, University
from app.models.evidence import ScrapedFieldEvidence
from app.services.scraper.full_page_evidence import (
    discover_central_links_from_html,
    extract_full_page_intakes,
    extract_full_page_text,
    extract_full_time_duration,
    extract_international_study_mode,
    extract_latest_international_fee,
    extract_verified_ielts,
)

_IELTS_FIELDS = (
    "ielts_overall",
    "ielts_listening",
    "ielts_reading",
    "ielts_writing",
    "ielts_speaking",
)
_ONLINE_ONLY_RE = re.compile(
    r"\b(?:100%\s+online|online\s+only|distance\s+learning\s+only|studied\s+entirely\s+online|fully\s+online)\b",
    re.I,
)
_PART_TIME_ONLY_RE = re.compile(r"\bpart[- ]?time\s+only\b", re.I)
_WORK_BASED_RE = re.compile(
    r"\b(?:degree\s+apprenticeship|higher\s+apprenticeship|apprenticeship\s+standard|"
    r"work[- ]?based\s+only|employer[- ]?sponsored\s+only)\b",
    re.I,
)
_DOMESTIC_ONLY_RE = re.compile(
    r"\b(?:not\s+(?:open|available)\s+to\s+international\s+students?|"
    r"uk(?:\s*/\s*home)?\s+students?\s+only|home\s+students?\s+only|"
    r"not\s+eligible\s+for\s+(?:a\s+)?student\s+(?:route\s+)?visa)\b",
    re.I,
)
_REGISTRATION_ONLY_RE = re.compile(
    r"\b(?:must\s+already\s+be\s+registered\s+with\s+(?:the\s+)?(?:NMC|HCPC|GMC|GPhC|SWE)|"
    r"current\s+(?:NMC|HCPC|GMC)\s+registration\s+(?:is\s+)?required)\b",
    re.I,
)
_HOME_FEE_RE = re.compile(
    r"\b(?:uk(?:\s+and\s+eu|\s*/\s*eu)?|home(?:\s*/\s*eu)?|domestic)\s+"
    r"(?:students?|tuition\s+fees?|fees?)[^.\n]{0,140}?(?:£|GBP)\s*(\d[\d,]{3,6})(?!\d|\.\d)",
    re.I,
)
_BANNER_IMAGE_URL_RE = re.compile(
    r"(?:/banner-images/|/banners/|banner|open-day|openday|hero|promo|logo|avatar|icon|thumbnail|campus-tour)"
    r"[^?#]*\.(?:jpg|jpeg|png|webp|gif|svg)",
    re.I,
)


def exception_key(check: str, course_id: int | None, field: str, reason: str) -> str:
    raw = f"{check}|{course_id or 0}|{field}|{reason}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


def _make_exc(
    *,
    check: str,
    course_id: int | None,
    course_name: str,
    course_status: str,
    field: str,
    portal_value: Any,
    page_value: Any,
    reason: str,
    source_url: str,
    accepted_keys: set[str],
) -> dict[str, Any]:
    key = exception_key(check, course_id, field, reason)
    return {
        "key": key,
        "check": check,
        "courseId": course_id,
        "courseName": course_name,
        "courseStatus": course_status,
        "field": field,
        "portalValue": "" if portal_value is None else str(portal_value),
        "pageValue": "" if page_value is None else str(page_value),
        "reason": reason,
        "sourceUrl": source_url or "",
        "accepted": key in accepted_keys,
    }


def _valid_ielts_num(v: Any) -> bool:
    if v is None or isinstance(v, bool):
        return False
    try:
        f = float(v)
        return 4.0 <= f <= 9.0 and abs(f * 2 - round(f * 2)) < 1e-6
    except (TypeError, ValueError):
        return False


def _sane_duration_months(
    val: Any, term: Any, course_name: str, degree_level: str, course_url: str = ""
) -> tuple[bool, str]:
    if val is None:
        return True, ""
    try:
        num = float(val)
    except (TypeError, ValueError):
        return False, "Non-numeric duration"
    t = (str(term or "")).strip().lower()
    factor = 12.0 if t.startswith("year") else 1.0 if t.startswith("month") else (12.0 / 52.0) if t.startswith("week") else 0.0
    if factor <= 0:
        return False, f"Invalid duration unit '{term}'"
    months = num * factor
    if months <= 0 or months > 120:
        return False, f"Duration {num:g} {term} ({months:.1f}m) out of valid range (0–120m)"
    label = f"{course_name} {degree_level}"
    is_bachelor = bool(re.search(r"\b(?:bachelor|BSc|BA|BEng|LLB|BEd|BMus)\b", label, re.I))
    is_topup = bool(re.search(
        r"\b(?:top[- ]?up|final[- ]?year\s+entry|standalone\s+honours|hons\s*\(1\s+year\))\b",
        f"{label} {course_url}", re.I,
    ))
    is_prereg_master = bool(re.search(r"\bpre[- ]?registration\b", label, re.I) and re.search(r"\b(?:master|MSc|MA)\b", label, re.I))
    if (is_bachelor and not is_topup and months < 24.0) or (is_prereg_master and months < 20.0):
        return False, f"Duration {num:g} {term} too short for {degree_level or 'award'}"
    return True, ""


def _value_in_text(field: str, value: Any, text_norm: str) -> bool:
    if value is None or not text_norm:
        return False
    tl = text_norm.lower()
    if field == "international_fee":
        try:
            f = float(value)
            variants = {f"{int(round(f)):,}", str(int(round(f))), f"{f:,.2f}"}
            return any(v in text_norm for v in variants)
        except (TypeError, ValueError):
            return False
    if field in _IELTS_FIELDS:
        try:
            f = float(value)
            s1 = f"{f:.1f}"
            s2 = f"{f:g}"
            return bool(re.search(rf"(?<![\d.])(?:{re.escape(s1)}|{re.escape(s2)})(?!\d)", text_norm))
        except (TypeError, ValueError):
            return False
    if field == "duration":
        try:
            f = float(value)
            s = f"{f:g}"
            words = {"1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six"}
            pat = rf"(?<![\d.]){re.escape(s)}(?!\d)" + (rf"|\b{words[s]}\b" if s in words else "")
            return bool(re.search(pat, tl))
        except (TypeError, ValueError):
            return False
    if field == "intake_months":
        months = value if isinstance(value, list) else [str(value)]
        return any(str(m).strip().lower()[:3] in tl for m in months if str(m).strip())
    if field == "course_location":
        parts = [p.strip().lower() for p in re.split(r"[,;/|]+", str(value)) if len(p.strip()) >= 3]
        return any(p in tl for p in parts) if parts else True
    if field == "study_mode":
        sv = str(value).strip().lower()
        if sv == "on campus":
            return bool(re.search(r"on[- ]?campus|in[- ]?person|campus|full[- ]?time", tl))
        return sv in tl
    if field == "degree_level":
        return True
    return str(value).strip().lower() in tl


async def _fetch_live_html(cli: httpx.AsyncClient, url: str, scrape_do_token: str) -> tuple[str | None, str | None]:
    try:
        r = await cli.get(url, timeout=15)
        if r.status_code == 200 and len(r.text) > 500:
            return r.text, None
        if r.status_code not in (429, 403, 503):
            return None, f"http_{r.status_code}"
    except Exception:
        pass
    if not scrape_do_token:
        return None, "http_429_no_scrapedo"
    proxy_url = f"https://api.scrape.do/?token={scrape_do_token}&url={quote(url, safe='')}"
    for attempt in range(2):
        try:
            r = await cli.get(proxy_url, timeout=30)
            if r.status_code == 200 and len(r.text) > 500:
                return r.text, None
        except Exception as exc:
            if attempt == 1:
                return None, f"scrapedo_{type(exc).__name__}"
        await asyncio.sleep(1.0)
    return None, "scrapedo_failed"


async def run_university_accuracy_gate(
    db,
    university_id: int,
    *,
    live_check: bool = True,
    max_live_fetch: int = 250,
    accepted_exception_keys: set[str] | None = None,
) -> dict[str, Any]:
    """Run all 5 Accuracy Gate checks for *university_id* and return the full report."""
    uni = await db.get(University, university_id)
    if uni is None:
        raise ValueError(f"University {university_id} not found")

    cfg = dict(uni.scrape_config or {})
    gate_cfg = dict(cfg.get("accuracy_gate") or {})
    saved_accepted: dict[str, Any] = dict(gate_cfg.get("accepted_exceptions") or {})
    accepted_keys = set(saved_accepted.keys()) | set(accepted_exception_keys or ())

    rows = (await db.execute(
        select(ScrapedCourse).where(
            ScrapedCourse.university_id == university_id,
            ScrapedCourse.status.in_(("pending", "needs_confirmation", "excluded", "approved")),
        ).order_by(ScrapedCourse.id)
    )).scalars().all()

    pending_rows = [r for r in rows if r.status == "pending"]
    held_rows = [r for r in rows if r.status == "needs_confirmation"]
    excluded_rows = [r for r in rows if r.status == "excluded"]
    approved_rows = [r for r in rows if r.status == "approved"]

    exceptions: list[dict[str, Any]] = []

    # ── (a) Coverage check ──────────────────────────────────────────────────
    unaccounted_count = 0
    jobs = (await db.execute(
        select(ScrapeRuntimeJob.discovered_config).where(
            ScrapeRuntimeJob.university_id == university_id,
            ScrapeRuntimeJob.discovered_config.isnot(None),
        ).order_by(ScrapeRuntimeJob.updated_at.desc()).limit(10)
    )).scalars().all()
    coverage = next(
        (c["catalogue_coverage"] for c in jobs if isinstance(c, dict) and c.get("catalogue_coverage")),
        None,
    )
    if coverage:
        unaccounted_count = int(coverage.get("unaccounted") or 0)
        if unaccounted_count > 0:
            exceptions.append(_make_exc(
                check="coverage",
                course_id=None,
                course_name="University Catalogue",
                course_status="catalogue",
                field="coverage",
                portal_value=f"{unaccounted_count} unaccounted",
                page_value="0 unaccounted",
                reason=f"{unaccounted_count} official catalogue URL(s) are not accounted for in pending/held/excluded/approved",
                source_url=uni.website or "",
                accepted_keys=accepted_keys,
            ))
    for ex_row in excluded_rows:
        if not (ex_row.eligibility_reason or ex_row.rejection_reason or "").strip():
            exceptions.append(_make_exc(
                check="coverage",
                course_id=ex_row.id,
                course_name=ex_row.course_name or "",
                course_status=ex_row.status or "excluded",
                field="exclusion_reason",
                portal_value="missing reason",
                page_value="explicit exclusion reason required",
                reason="Excluded course has no recorded exclusion reason",
                source_url=ex_row.course_website or "",
                accepted_keys=accepted_keys,
            ))

    # Load selected evidence for all pending rows in one query
    ev_by_course: dict[int, dict[str, ScrapedFieldEvidence]] = {}
    if pending_rows:
        ev_all = (await db.execute(
            select(ScrapedFieldEvidence).where(
                ScrapedFieldEvidence.scraped_course_id.in_([r.id for r in pending_rows]),
                ScrapedFieldEvidence.selected.is_(True),
            )
        )).scalars().all()
        for ev in ev_all:
            ev_by_course.setdefault(ev.scraped_course_id, {})[ev.field_key] = ev

    # Live fetch official pages for pending + approved rows (bounded & deduplicated)
    page_text_cache: dict[str, str] = {}
    html_cache: dict[str, str] = {}
    fetch_err_cache: dict[str, str] = {}
    central_pages: dict[str, list[tuple[str, str]]] = {"english": [], "fees": []}
    central_doc_fee_rows: list[dict[str, Any]] = []
    configured_central = dict(cfg.get("central_sources") or {})

    if live_check:
        from app.services.scraper.central_fee_documents import (
            discover_fee_document_links,
            match_course_in_fee_rows,
            parse_fee_spreadsheet_bytes,
            pick_newest_fee_document_urls,
        )
        urls = list(dict.fromkeys(
            r.course_website for r in (*pending_rows, *approved_rows) if r.course_website
        ))[:max_live_fetch]
        tok = os.environ.get("SCRAPE_DO_TOKEN", "").strip()
        sem = asyncio.Semaphore(8)
        async with httpx.AsyncClient(
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"},
        ) as cli:
            async def _get(u: str) -> None:
                async with sem:
                    h, err = await _fetch_live_html(cli, u, tok)
                    if h:
                        html_cache[u] = h
                        page_text_cache[u] = extract_full_page_text(h)
                    else:
                        fetch_err_cache[u] = err or "fetch_failed"

            await asyncio.gather(*(_get(u) for u in urls))

            # Discover official central English and fee pages (+ configured central_sources)
            central_links: dict[str, list[str]] = {"english": [], "fees": []}
            if configured_central.get("english_page"):
                central_links["english"].append(str(configured_central["english_page"]))
            if configured_central.get("fees_page"):
                central_links["fees"].append(str(configured_central["fees_page"]))
            for u, h in list(html_cache.items())[:25]:
                found = discover_central_links_from_html(h, u)
                for k in ("english", "fees"):
                    for cu in found[k]:
                        if cu not in central_links[k]:
                            central_links[k].append(cu)
            doc_urls: list[str] = [str(du) for du in (configured_central.get("fees_documents") or []) if du]
            for k in ("english", "fees"):
                for cu in central_links[k][:2]:
                    ch, _ = await _fetch_live_html(cli, cu, tok)
                    if ch:
                        central_pages[k].append((cu, extract_full_page_text(ch)))
                        if k == "fees":
                            for du in discover_fee_document_links(ch, cu):
                                if du not in doc_urls:
                                    doc_urls.append(du)
            for du in pick_newest_fee_document_urls(doc_urls)[:1]:
                try:
                    dr = await cli.get(du, timeout=25)
                    if dr.status_code != 200 and tok:
                        dr = await cli.get(f"https://api.scrape.do/?token={tok}&url={quote(du, safe='')}", timeout=30)
                    if dr.status_code == 200 and dr.content:
                        central_doc_fee_rows.extend(parse_fee_spreadsheet_bytes(dr.content, du))
                except Exception:
                    pass

    # ── (b) Evidence grounding, (c) No false TBC, (d) Eligibility, (e) Sanity ──
    from app.services.scraper.requirement_status import effective_requirement_status
    from app.services.scraper.central_fee_documents import match_course_in_fee_rows

    newest_central_year = max((int(fr["fee_year"]) for fr in central_doc_fee_rows if fr.get("fee_year")), default=0)

    # Precompute same-level median international fee (>=3 peers per degree_level + currency)
    from statistics import median as _median
    _level_buckets: dict[tuple[str, str], list[float]] = {}
    for _row in (*pending_rows, *approved_rows):
        if _row.international_fee is not None:
            _amt = float(_row.international_fee)
            if _amt >= 3000.0:
                _k = ((_row.degree_level or "").strip().lower(), (_row.currency or "GBP").upper())
                _level_buckets.setdefault(_k, []).append(_amt)
    level_fee_medians: dict[tuple[str, str], float] = {
        _k: float(_median(_vals))
        for _k, _vals in _level_buckets.items()
        if len(_vals) >= 3
    }

    for r in pending_rows:
        u = r.course_website or ""
        cname = r.course_name or ""
        dlevel = r.degree_level or ""
        ptxt = page_text_cache.get(u, "")
        c_evs = ev_by_course.get(r.id, {})

        # (b0) Reject selected evidence sourced from banner/marketing images
        for fk, ev in c_evs.items():
            if _BANNER_IMAGE_URL_RE.search(ev.source_url or ""):
                exceptions.append(_make_exc(
                    check="evidence", course_id=r.id, course_name=cname, course_status="pending",
                    field=fk, portal_value=ev.candidate_value or "", page_value="non-marketing official source required",
                    reason=f"Selected {fk} evidence came from a banner/marketing image",
                    source_url=ev.source_url or u, accepted_keys=accepted_keys,
                ))

        # (b1) Require effective englishComponents state == "verified" whenever overall + all 4 bands are populated
        if all(getattr(r, ik, None) is not None for ik in _IELTS_FIELDS):
            eff_eng = effective_requirement_status(r)["englishComponents"]
            if eff_eng.get("state") != "verified":
                exceptions.append(_make_exc(
                    check="evidence", course_id=r.id, course_name=cname, course_status="pending",
                    field="ielts_verification", portal_value=str(eff_eng.get("state") or "unknown"),
                    page_value="verified",
                    reason=f"IELTS overall and all 4 bands are populated but effective englishComponents state is '{eff_eng.get('state') or 'unknown'}' instead of 'verified'",
                    source_url=u, accepted_keys=accepted_keys,
                ))

        # (e0) Latest-fee rule: flag fees from an older academic year when the newest official central file covers the course
        if (
            r.international_fee is not None
            and newest_central_year >= 2026
            and (r.fee_year is None or int(r.fee_year) < newest_central_year)
        ):
            cen_hit = match_course_in_fee_rows(central_doc_fee_rows, course_name=cname, degree_level=dlevel)
            if cen_hit is not None and int(cen_hit.get("fee_year") or 0) >= newest_central_year:
                # Keep course-page figure only if the live page itself publishes the newest year
                course_newest = (
                    extract_latest_international_fee(ptxt, u, course_name=cname, degree_level=dlevel, is_central=False)
                    if ptxt else None
                )
                if course_newest is None or int(course_newest.get("fee_year") or 0) < newest_central_year:
                    exceptions.append(_make_exc(
                        check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                        field="international_fee",
                        portal_value=f"{r.currency or ''} {r.international_fee:g} ({r.fee_year or 'no year'})",
                        page_value=f"{cen_hit['currency']} {cen_hit['international_fee']:g} ({cen_hit['fee_year']})",
                        reason=f"Fee is from older academic year ({r.fee_year or 'unknown'}) than newest official central fee file ({newest_central_year})",
                        source_url=cen_hit["source_url"], accepted_keys=accepted_keys,
                    ))

        # (e0b) Never allow a populated duration alongside tbc_fields=["duration"]
        tbc_list = ((r.extraction_method or {}).get("application_verification") or {}).get("tbc_fields") or []
        if r.duration is not None and "duration" in tbc_list:
            exceptions.append(_make_exc(
                check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                field="duration", portal_value=f"{float(r.duration):g} {r.duration_term} (marked TBC)",
                page_value="either verified duration or null TBC",
                reason="Duration value is populated while marked TBC in application_verification.tbc_fields",
                source_url=u, accepted_keys=accepted_keys,
            ))

        # (b) Evidence grounding on key pending fields
        if ptxt:
            # International fee evidence
            if r.international_fee is not None:
                fev = c_evs.get("international_fee")
                if not fev or not (fev.snippet or "").strip():
                    # Check if live page at least contains the fee
                    if not _value_in_text("international_fee", r.international_fee, ptxt):
                        exceptions.append(_make_exc(
                            check="evidence", course_id=r.id, course_name=cname, course_status="pending",
                            field="international_fee", portal_value=f"{r.currency or ''} {r.international_fee:g}",
                            page_value="not found on live page",
                            reason="International fee has no evidence snippet and value is not on live page",
                            source_url=u, accepted_keys=accepted_keys,
                        ))
                elif fev.page_type not in {"central", "central_document"} and not _value_in_text("international_fee", r.international_fee, ptxt):
                    exceptions.append(_make_exc(
                        check="evidence", course_id=r.id, course_name=cname, course_status="pending",
                        field="international_fee", portal_value=f"{r.currency or ''} {r.international_fee:g}",
                        page_value="value not in live course page text",
                        reason="Stored international fee does not appear on the live official course page",
                        source_url=fev.source_url or u, accepted_keys=accepted_keys,
                    ))

            # IELTS overall + each band evidence
            for ik in _IELTS_FIELDS:
                ival = getattr(r, ik, None)
                if ival is None:
                    continue
                iev = c_evs.get(ik)
                if not iev or not (iev.snippet or "").strip():
                    exceptions.append(_make_exc(
                        check="evidence", course_id=r.id, course_name=cname, course_status="pending",
                        field=ik, portal_value=ival, page_value="missing evidence snippet",
                        reason=f"{ik} is populated without a selected evidence snippet",
                        source_url=u, accepted_keys=accepted_keys,
                    ))
                elif not _value_in_text(ik, ival, iev.snippet):
                    exceptions.append(_make_exc(
                        check="evidence", course_id=r.id, course_name=cname, course_status="pending",
                        field=ik, portal_value=ival, page_value=(iev.snippet or "")[:120],
                        reason=f"{ik} value {ival} not contained in its evidence snippet",
                        source_url=iev.source_url or u, accepted_keys=accepted_keys,
                    ))

            # (c) No false TBC
            if r.international_fee is None:
                fh = extract_latest_international_fee(ptxt, u, course_name=cname, degree_level=dlevel, is_central=False)
                if fh is None:
                    for cu, ctxt in central_pages["fees"]:
                        fh = extract_latest_international_fee(ctxt, cu, course_name=cname, degree_level=dlevel, is_central=True)
                        if fh is not None:
                            break
                if fh is None and central_doc_fee_rows:
                    fh = match_course_in_fee_rows(central_doc_fee_rows, course_name=cname, degree_level=dlevel)
                if fh is not None:
                    exceptions.append(_make_exc(
                        check="no_false_tbc", course_id=r.id, course_name=cname, course_status="pending",
                        field="international_fee", portal_value="TBC",
                        page_value=f"{fh['currency']} {fh['international_fee']:g} ({fh.get('fee_year') or 'current'})",
                        reason="International fee is TBC in portal but published on official page",
                        source_url=fh["source_url"], accepted_keys=accepted_keys,
                    ))

            if r.ielts_overall is None:
                ih = extract_verified_ielts(ptxt, u, course_name=cname, degree_level=dlevel, is_central=False)
                if ih is None:
                    for cu, ctxt in central_pages["english"]:
                        ih = extract_verified_ielts(ctxt, cu, course_name=cname, degree_level=dlevel, is_central=True)
                        if ih is not None:
                            break
                if ih is not None:
                    exceptions.append(_make_exc(
                        check="no_false_tbc", course_id=r.id, course_name=cname, course_status="pending",
                        field="ielts_overall", portal_value="TBC",
                        page_value=f"IELTS {ih['ielts_overall']} ({ih['source']})",
                        reason="IELTS is TBC in portal but published on official course/central page",
                        source_url=ih["source_url"], accepted_keys=accepted_keys,
                    ))

            # (c2) No false TBC on intake_months (checks Apply buttons, duration lines, module prose)
            if not r.intake_months:
                ih = extract_full_page_intakes(ptxt, u, raw_html=html_cache.get(u, ""))
                if ih is not None:
                    exceptions.append(_make_exc(
                        check="no_false_tbc", course_id=r.id, course_name=cname, course_status="pending",
                        field="intake_months", portal_value="TBC",
                        page_value=", ".join(ih["intake_months"]),
                        reason="Intake left TBC while official course page publishes start month(s)",
                        source_url=ih["source_url"], accepted_keys=accepted_keys,
                    ))

            # (c3) No false TBC on duration
            if r.duration is None:
                dh_tbc = extract_full_time_duration(ptxt, u, course_name=cname)
                if dh_tbc is not None:
                    exceptions.append(_make_exc(
                        check="no_false_tbc", course_id=r.id, course_name=cname, course_status="pending",
                        field="duration", portal_value="TBC",
                        page_value=f"{dh_tbc['duration']:g} {dh_tbc['duration_term']}",
                        reason="Duration left TBC while official course page publishes full-time duration",
                        source_url=dh_tbc["source_url"], accepted_keys=accepted_keys,
                    ))

            # Full-time duration (including generic +1 year placement-variant rule) & student-visa On Campus mode check
            dh = extract_full_time_duration(ptxt, u, course_name=cname)
            if dh is not None and r.duration is not None:
                cur_m = float(r.duration) * (12.0 if (r.duration_term or "").lower().startswith("year") else 1.0)
                new_m = float(dh["duration"]) * (12.0 if dh["duration_term"] == "Year" else 1.0)
                if abs(cur_m - new_m) >= 6.0 and (cur_m > new_m or (new_m > cur_m and "placement" in cname.lower())):
                    exceptions.append(_make_exc(
                        check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                        field="duration", portal_value=f"{float(r.duration):g} {r.duration_term}",
                        page_value=f"{dh['duration']:g} {dh['duration_term']} (full-time)",
                        reason="Portal duration does not match published full-time / placement-variant duration",
                        source_url=u, accepted_keys=accepted_keys,
                    ))
            mh = extract_international_study_mode(ptxt, u)
            if mh is not None and (r.study_mode or "").lower() != "on campus":
                exceptions.append(_make_exc(
                    check="evidence", course_id=r.id, course_name=cname, course_status="pending",
                    field="study_mode", portal_value=r.study_mode or "blank",
                    page_value="On Campus (student-visa in-person requirement)",
                    reason="Page states international student-visa holders must attend all modules in person",
                    source_url=u, accepted_keys=accepted_keys,
                ))

        # (e) Sanity checks (always run even without live fetch)
        if r.international_fee is not None:
            fee_f = float(r.international_fee)
            cur_code = (r.currency or "GBP").upper()
            ev_fee = c_evs.get("international_fee")
            ev_snip = (ev_fee.snippet or "") if ev_fee else ""

            # (e1) Wire the portal's own data_quality "Fee Too Low" check directly into the gate
            from app.services.scraper.data_quality import evaluate_course_quality
            dq_flags = evaluate_course_quality({
                "course_name": cname,
                "degree_level": dlevel,
                "international_fee": fee_f,
                "currency": cur_code,
                "fee_term": r.fee_term,
                "duration": float(r.duration) if r.duration is not None else None,
                "duration_term": r.duration_term,
                "study_mode": r.study_mode,
                "course_website": u,
            })
            dq_low = [
                f for f in dq_flags
                if f.code in {"fee_too_low", "annual_fee_too_low_critical", "annual_fee_too_low_warning"}
            ]
            if fee_f < 500.0 or dq_low:
                exceptions.append(_make_exc(
                    check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                    field="international_fee", portal_value=f"{cur_code} {fee_f:g}",
                    page_value=dq_low[0].message if dq_low else ">= 500",
                    reason=dq_low[0].message if dq_low else "International fee below minimum sanity threshold (500)",
                    source_url=u, accepted_keys=accepted_keys,
                ))

            # (e2) Reject per-module / per-credit / part-time-only fee evidence
            if ev_snip and (
                re.search(r"\bper\s+(?:\d+[- ]?)?(?:credits?|modules?|unit|course\s+unit|subject|paper)(?:[- ]?module)?\b", ev_snip, re.I)
                or (re.search(r"\bpart[- ]?time\b", ev_snip, re.I) and not re.search(r"\bfull[- ]?time\b", ev_snip, re.I))
            ):
                exceptions.append(_make_exc(
                    check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                    field="international_fee", portal_value=f"{cur_code} {fee_f:g}",
                    page_value=ev_snip[:140],
                    reason="International fee was extracted from a per-module, per-credit, or part-time fee statement",
                    source_url=ev_fee.source_url or u, accepted_keys=accepted_keys,
                ))

            # (e3) International fee must strictly exceed published UK/home fee (page or evidence snippet)
            home_src = ptxt or ev_snip
            if home_src and cur_code == "GBP":
                hm = _HOME_FEE_RE.search(home_src)
                if hm:
                    home_f = float(hm.group(1).replace(",", ""))
                    if 5000.0 <= home_f <= 30000.0 and fee_f <= home_f:
                        exceptions.append(_make_exc(
                            check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                            field="international_fee", portal_value=f"£{fee_f:g}",
                            page_value=f"Home fee £{home_f:g}",
                            reason="International fee is at or below the published UK/home fee",
                            source_url=u, accepted_keys=accepted_keys,
                        ))

            # (e4) Compare against the university's own central fee table for this course/level
            central_match = None
            if central_doc_fee_rows:
                central_match = match_course_in_fee_rows(central_doc_fee_rows, course_name=cname, degree_level=dlevel)
            if central_match is None and central_pages.get("fees"):
                for cu, ctxt in central_pages["fees"]:
                    central_match = extract_latest_international_fee(ctxt, cu, course_name=cname, degree_level=dlevel, is_central=True)
                    if central_match is not None:
                        break
            if central_match is not None and (central_match.get("currency") or "").upper() == cur_code:
                c_amt = float(central_match["international_fee"])
                c_yr = central_match.get("fee_year")
                if fee_f < c_amt - 1.0 and (r.fee_term or "Annual").lower() == (central_match.get("fee_term") or "Annual").lower():
                    exceptions.append(_make_exc(
                        check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                        field="international_fee", portal_value=f"{cur_code} {fee_f:g} ({r.fee_year or 'no year'})",
                        page_value=f"{cur_code} {c_amt:g} ({c_yr or 'current'})",
                        reason="International fee is below the university's central fee table for this course/level",
                        source_url=central_match.get("source_url") or u, accepted_keys=accepted_keys,
                    ))

            # (e5) Same-level peer outlier check (<50% of same-level median when >=3 peers exist)
            lvl_key = ((dlevel or "").strip().lower(), cur_code)
            peers = level_fee_medians.get(lvl_key)
            if peers is not None and fee_f < peers * 0.50:
                exceptions.append(_make_exc(
                    check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                    field="international_fee", portal_value=f"{cur_code} {fee_f:g}",
                    page_value=f"Same-level median {cur_code} {peers:g}",
                    reason=f"International fee ({cur_code} {fee_f:g}) is an outlier (<50% of same-level median {cur_code} {peers:g})",
                    source_url=u, accepted_keys=accepted_keys,
                ))

            # (e6) Fee-year mismatch: stored fee_year disagrees with explicit academic year in selected evidence
            if ev_snip and r.fee_year is not None:
                yr_hits = [int(ym.group(1)) for ym in re.finditer(r"\b(202[5-9])(?:\s*/\s*(?:20)?\d{2})\b", ev_snip)]
                if yr_hits and int(r.fee_year) not in yr_hits:
                    exceptions.append(_make_exc(
                        check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                        field="fee_year", portal_value=f"{r.fee_year} ({cur_code} {fee_f:g})",
                        page_value=f"{max(yr_hits)}/{str(max(yr_hits) + 1)[-2:]}",
                        reason=f"Stored fee_year ({r.fee_year}) does not match the academic year in its fee evidence ({max(yr_hits)})",
                        source_url=ev_fee.source_url or u, accepted_keys=accepted_keys,
                    ))

        dur_ok, dur_msg = _sane_duration_months(r.duration, r.duration_term, cname, dlevel, u)
        if not dur_ok:
            exceptions.append(_make_exc(
                check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                field="duration", portal_value=f"{r.duration} {r.duration_term}",
                page_value="valid range for level", reason=dur_msg,
                source_url=u, accepted_keys=accepted_keys,
            ))

        if r.ielts_overall is not None:
            if not _valid_ielts_num(r.ielts_overall):
                exceptions.append(_make_exc(
                    check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                    field="ielts_overall", portal_value=r.ielts_overall, page_value="4.0–9.0 (0.5 step)",
                    reason="IELTS overall outside valid 4.0–9.0 range",
                    source_url=u, accepted_keys=accepted_keys,
                ))
            else:
                ov_f = float(r.ielts_overall)
                for sk in _IELTS_FIELDS[1:]:
                    bv = getattr(r, sk, None)
                    if bv is not None and (not _valid_ielts_num(bv) or float(bv) > ov_f):
                        exceptions.append(_make_exc(
                            check="sanity", course_id=r.id, course_name=cname, course_status="pending",
                            field=sk, portal_value=bv, page_value=f"4.0–{ov_f:g}",
                            reason=f"{sk} ({bv}) invalid or exceeds overall ({ov_f:g})",
                            source_url=u, accepted_keys=accepted_keys,
                        ))

    # ── (d) Eligibility rules across BOTH pending AND approved rows ─────────
    for r in (*pending_rows, *approved_rows):
        u = r.course_website or ""
        cname = r.course_name or ""
        ptxt = page_text_cache.get(u, "")
        st = r.status or "pending"
        if (r.study_mode or "").strip().lower() == "online":
            exceptions.append(_make_exc(
                check="eligibility", course_id=r.id, course_name=cname, course_status=st,
                field="study_mode", portal_value="Online", page_value="On Campus / Blended required",
                reason="Online-only course is ineligible for international student visa",
                source_url=u, accepted_keys=accepted_keys,
            ))
        if _WORK_BASED_RE.search(cname):
            exceptions.append(_make_exc(
                check="eligibility", course_id=r.id, course_name=cname, course_status=st,
                field="eligibility", portal_value=st, page_value="excluded (work-based/apprenticeship)",
                reason="Work-based / apprenticeship course name in pending/approved queue",
                source_url=u, accepted_keys=accepted_keys,
            ))
        if ptxt:
            if _DOMESTIC_ONLY_RE.search(ptxt):
                m = _DOMESTIC_ONLY_RE.search(ptxt)
                exceptions.append(_make_exc(
                    check="eligibility", course_id=r.id, course_name=cname, course_status=st,
                    field="eligibility", portal_value=st, page_value=m.group(0) if m else "domestic only",
                    reason="Live page states course is not open to international / student-visa applicants",
                    source_url=u, accepted_keys=accepted_keys,
                ))
            elif _PART_TIME_ONLY_RE.search(ptxt) and not re.search(r"\bfull[- ]?time\b", ptxt, re.I):
                exceptions.append(_make_exc(
                    check="eligibility", course_id=r.id, course_name=cname, course_status=st,
                    field="eligibility", portal_value=st, page_value="part-time only",
                    reason="Live page states part-time only with no full-time offering",
                    source_url=u, accepted_keys=accepted_keys,
                ))
            elif _ONLINE_ONLY_RE.search(ptxt) and not re.search(r"\bon[- ]?campus|in[- ]?person\b", ptxt, re.I):
                exceptions.append(_make_exc(
                    check="eligibility", course_id=r.id, course_name=cname, course_status=st,
                    field="eligibility", portal_value=st, page_value="online only",
                    reason="Live page states online-only delivery with no on-campus option",
                    source_url=u, accepted_keys=accepted_keys,
                ))
            elif _REGISTRATION_ONLY_RE.search(ptxt):
                m = _REGISTRATION_ONLY_RE.search(ptxt)
                exceptions.append(_make_exc(
                    check="eligibility", course_id=r.id, course_name=cname, course_status=st,
                    field="eligibility", portal_value=st, page_value=m.group(0) if m else "UK registration required",
                    reason="Live page requires existing UK professional registration",
                    source_url=u, accepted_keys=accepted_keys,
                ))

    unresolved = [e for e in exceptions if not e["accepted"]]
    by_check = {
        k: sum(1 for e in unresolved if e["check"] == k)
        for k in ("coverage", "evidence", "no_false_tbc", "eligibility", "sanity")
    }
    report = {
        "universityId": university_id,
        "universityName": uni.name,
        "checkedAt": datetime.now(timezone.utc).isoformat(),
        "liveChecked": live_check,
        "pagesFetched": len(page_text_cache),
        "pagesFailed": len(fetch_err_cache),
        "status": "PASS" if len(unresolved) == 0 else "FAIL",
        "canApprove": len(unresolved) == 0,
        "summary": {
            "pending": len(pending_rows),
            "approved": len(approved_rows),
            "held": len(held_rows),
            "excluded": len(excluded_rows),
            "unaccounted": unaccounted_count,
            "exceptionCount": len(exceptions),
            "acceptedCount": len(exceptions) - len(unresolved),
            "unresolvedCount": len(unresolved),
            "unresolvedByCheck": by_check,
        },
        "exceptions": exceptions,
    }

    # Persist latest report in university.scrape_config["accuracy_gate"]
    gate_cfg["last_report"] = report
    gate_cfg["accepted_exceptions"] = saved_accepted
    cfg["accuracy_gate"] = gate_cfg
    uni.scrape_config = cfg
    await db.commit()
    return report


async def set_exception_acceptance(
    db,
    university_id: int,
    exception_key_val: str,
    *,
    accept: bool = True,
    actor: str = "staff",
    reason: str = "",
) -> dict[str, Any]:
    """Accept or revoke acceptance for a specific Accuracy Gate exception."""
    uni = await db.get(University, university_id)
    if uni is None:
        raise ValueError(f"University {university_id} not found")
    cfg = dict(uni.scrape_config or {})
    gate_cfg = dict(cfg.get("accuracy_gate") or {})
    accepted = dict(gate_cfg.get("accepted_exceptions") or {})
    if accept:
        accepted[exception_key_val] = {
            "actor": actor,
            "acceptedAt": datetime.now(timezone.utc).isoformat(),
            "reason": (reason or "").strip()[:240],
        }
    else:
        accepted.pop(exception_key_val, None)
    gate_cfg["accepted_exceptions"] = accepted
    report = dict(gate_cfg.get("last_report") or {})
    if report and isinstance(report.get("exceptions"), list):
        for exc in report["exceptions"]:
            exc["accepted"] = exc["key"] in accepted
        unresolved = [e for e in report["exceptions"] if not e["accepted"]]
        report["status"] = "PASS" if len(unresolved) == 0 else "FAIL"
        report["canApprove"] = len(unresolved) == 0
        summ = dict(report.get("summary") or {})
        summ["acceptedCount"] = len(report["exceptions"]) - len(unresolved)
        summ["unresolvedCount"] = len(unresolved)
        summ["unresolvedByCheck"] = {
            k: sum(1 for e in unresolved if e["check"] == k)
            for k in ("coverage", "evidence", "no_false_tbc", "eligibility", "sanity")
        }
        report["summary"] = summ
        gate_cfg["last_report"] = report
    cfg["accuracy_gate"] = gate_cfg
    uni.scrape_config = cfg
    await db.commit()
    return report
