"""Audited preservation of application holds and source-verified candidate checks."""
import asyncio
import json
import logging
import re
from types import SimpleNamespace

from sqlalchemy import select

from .application_policy import HOLD, EXCLUDED, PROTECTED, apply_policy, sign_proof, values_of

_BOT_WALL_RE = re.compile(
    r"(?:\b(?:403|429|503)\b|forbidden|too\s+many\s+requests|rate\s*limit|"
    r"cloudflare|bot\s*(?:wall|protection|challenge)|challenge\s*(?:page|shell)|"
    r"access\s+denied|just\s+a\s+moment|attention\s+required)",
    re.I,
)


def _is_bot_wall_or_rate_limit_error(exc: BaseException) -> bool:
    """Return True when a live re-check was blocked by 403/429/503, a bot wall, or a transient timeout."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None) if resp is not None else None
    if status in (403, 429, 503):
        return True
    return bool(_BOT_WALL_RE.search(f"{type(exc).__name__}: {exc}"))


def _load_live_uni_config(uni, home: str = ""):
    """Load the university's current YAML config fresh from disk (uncached)."""
    if not uni:
        return None
    from urllib.parse import urlparse
    from .config import get_config_for_host
    scrape_url = (home or getattr(uni, "scrape_url", None) or getattr(uni, "website", None) or "").strip()
    if not scrape_url:
        return None
    try:
        return get_config_for_host(
            hostname=(urlparse(scrape_url).netloc or "").lower(),
            name=getattr(uni, "name", "") or "",
            scrape_url=scrape_url,
            university_id=getattr(uni, "id", None),
            db_scrape_config=getattr(uni, "scrape_config", None),
            create_missing_stub=False,
        )
    except Exception:
        return None


_CENTRAL_SOURCES_CACHE: dict[int, tuple[float, list[dict]]] = {}
_CENTRAL_ATTEMPTED_CACHE: dict[int, tuple[float, bool, bool, set[str]]] = {}
_CENTRAL_SOURCES_TTL_S = 900.0


def _single_campus_city(uni) -> str | None:
    """Return the university's city when the university has a single campus; None for multi-campus."""
    city = str(getattr(uni, "city", None) or "").strip() if uni is not None else ""
    if not city or len(city) > 60:
        return None
    if any(sep in city for sep in (",", "/", ";", "&")) or city.lower() in {
        "multiple", "various", "multi-campus", "online", "unknown", "tbc", "n/a",
    }:
        return None
    return city


async def _resolve_central_sources(
    uni,
    uni_cfg,
    supplied: list[dict] | None = None,
    *,
    course_html: str | None = None,
    home: str = "",
) -> list[dict]:
    """Return official central English/fees/dates HTML sources (cached per university).

    Always merges ``supplied`` sources (e.g. a prefetched fees page) with
    configured/cached central sources (e.g. central English / entry pages),
    deduplicating by URL, so supplying a fees page never disables central
    English or intake verification.

    When no configured or supplied English central source yielded usable HTML
    and ``course_html`` is available, auto-discovers a same-domain central
    English requirements link directly from ``course_html`` and caches it.
    """
    out: list[dict] = [s for s in (supplied or []) if isinstance(s, dict) and s.get("url") and s.get("html")]
    if uni is None:
        return out
    seen_out: set[str] = {str(s["url"]).strip() for s in out}
    import time
    uid = getattr(uni, "id", None)
    now_t = time.monotonic()
    cfg_already_fetched = False
    auto_eng_already_attempted = False
    auto_dates_already_attempted = False
    attempted_urls: set[str] = set()
    if uid is not None and uid in _CENTRAL_SOURCES_CACHE:
        ts, cached = _CENTRAL_SOURCES_CACHE[uid]
        if now_t - ts < _CENTRAL_SOURCES_TTL_S:
            cfg_already_fetched = True
            for item in cached:
                u = str(item.get("url") or "").strip()
                if u and u not in seen_out:
                    seen_out.add(u)
                    out.append(item)
            att = _CENTRAL_ATTEMPTED_CACHE.get(uid)
            if att and now_t - att[0] < _CENTRAL_SOURCES_TTL_S:
                auto_eng_already_attempted = att[1]
                auto_dates_already_attempted = att[2]
                attempted_urls = set(att[3])
            has_eng_cached = any(str(s.get("kind") or "").lower() == "english" for s in out)
            has_dates_cached = any(str(s.get("kind") or "").lower() in ("dates", "intakes", "calendar") for s in out)
            if (
                not course_html
                or ((has_eng_cached or auto_eng_already_attempted) and (has_dates_cached or auto_dates_already_attempted))
            ):
                return out

    # Collect configured central URLs from uni.scrape_config + uni_cfg (skip on cache hit)
    urls: list[tuple[str, str, str | None]] = []
    seen_u: set[str] = set(seen_out) | attempted_urls

    def _add(kind: str, u: object, level: str | None = None):
        s = str(u or "").strip()
        if s.startswith(("http://", "https://")) and s not in seen_u:
            seen_u.add(s)
            urls.append((kind, s, level))

    if not cfg_already_fetched:
        sc = getattr(uni, "scrape_config", None) or {}
        if isinstance(sc, dict):
            up = sc.get("uniPages") or sc.get("uni_pages") or {}
            if isinstance(up, dict):
                _add("english", up.get("requirementsPage") or up.get("entryPage"))
                _add("english", up.get("entryPageUG"), "undergraduate")
                _add("english", up.get("entryPagePG"), "postgraduate")
                _add("fees", up.get("feePage") or up.get("feesPage"))
                _add("dates", up.get("datesPage") or up.get("termDatesPage") or up.get("academicCalendarPage") or up.get("intakesPage"))
            rec = sc.get("recipe") or {}
            if isinstance(rec, dict):
                ar = rec.get("audience_recipe") or {}
                if isinstance(ar, dict):
                    _add("english", (ar.get("english") or {}).get("central_page"))
                    _add("fees", (ar.get("fees") or {}).get("central_page"))
                    _add("dates", (ar.get("dates") or ar.get("intakes") or {}).get("central_page"))
        if uni_cfg is not None:
            ext = getattr(uni_cfg, "extraction", None)
            eng = getattr(ext, "english", None) if ext else None
            fees = getattr(ext, "fees", None) if ext else None
            if eng:
                _add("english", getattr(eng, "central_page", None))
                _add("english", getattr(eng, "ug_central_page", None), "undergraduate")
                _add("english", getattr(eng, "pg_central_page", None), "postgraduate")
            if fees:
                _add("fees", getattr(fees, "central_page", None))

    fetched_cfg: list[dict] = []
    if urls:
        from .http_fetcher import fetch_html
        for kind, u, lvl in urls[:6]:
            attempted_urls.add(u)
            try:
                html = await asyncio.wait_for(fetch_html(u), timeout=15)
                if html and len(html) >= 200:
                    entry: dict = {"kind": kind, "url": u, "html": html}
                    if lvl:
                        entry["level"] = lvl
                    fetched_cfg.append(entry)
                    out.append(entry)
            except Exception:
                continue

    # Generic fallback: if no central English page is available yet, discover an
    # official same-domain English requirements link from the current course page.
    # Memoized per university within _CENTRAL_SOURCES_TTL_S so missing/403 pages
    # never trigger per-course HTTP fetch storms.
    has_english = any(str(s.get("kind") or "").lower() == "english" for s in out)
    if not has_english and course_html and not auto_eng_already_attempted:
        auto_eng_already_attempted = True
        base_url = (home or getattr(uni, "scrape_url", None) or getattr(uni, "website", None) or "").strip()
        if base_url.startswith(("http://", "https://")):
            try:
                from .central_pages import _english_url_specificity, _extract_english_link_candidates
                from .http_fetcher import fetch_html
                cands = [
                    u for u in set(_extract_english_link_candidates(course_html, base_url))
                    if u not in seen_u and _english_url_specificity(u) >= 0
                ]
                cands.sort(key=_english_url_specificity, reverse=True)
                for cand_url in cands[:2]:
                    attempted_urls.add(cand_url)
                    try:
                        html = await asyncio.wait_for(fetch_html(cand_url), timeout=15)
                        if html and len(html) >= 200 and re.search(r"\bielts\b", html, re.I):
                            entry = {"kind": "english", "url": cand_url, "html": html}
                            fetched_cfg.append(entry)
                            out.append(entry)
                            break
                    except Exception:
                        continue
            except Exception:
                pass

    # Generic fallback: if no central dates/academic-calendar page is available yet,
    # discover an official same-domain term-dates / academic-calendar link from course_html.
    has_dates = any(str(s.get("kind") or "").lower() in ("dates", "intakes", "calendar") for s in out)
    if not has_dates and course_html and not auto_dates_already_attempted:
        auto_dates_already_attempted = True
        base_url = (home or getattr(uni, "scrape_url", None) or getattr(uni, "website", None) or "").strip()
        if base_url.startswith(("http://", "https://")):
            try:
                from .central_pages import _dates_url_specificity, _extract_dates_link_candidates
                from .http_fetcher import fetch_html
                d_cands = [
                    u for u in set(_extract_dates_link_candidates(course_html, base_url))
                    if u not in seen_u and _dates_url_specificity(u) >= 0
                ]
                d_cands.sort(key=_dates_url_specificity, reverse=True)
                for cand_url in d_cands[:2]:
                    attempted_urls.add(cand_url)
                    try:
                        html = await asyncio.wait_for(fetch_html(cand_url), timeout=15)
                        if html and len(html) >= 200 and re.search(
                            r"\b(?:january|february|march|april|may|june|july|august|september|october|november|december|semester|term\s+date|academic\s+year)\b",
                            html,
                            re.I,
                        ):
                            entry = {"kind": "dates", "url": cand_url, "html": html}
                            fetched_cfg.append(entry)
                            out.append(entry)
                            break
                    except Exception:
                        continue
            except Exception:
                pass

    if uid is not None:
        prev = _CENTRAL_SOURCES_CACHE.get(uid)
        merged_cache = list(prev[1]) if (prev and now_t - prev[0] < _CENTRAL_SOURCES_TTL_S) else []
        cache_seen = {str(x.get("url") or "").strip() for x in merged_cache}
        for item in fetched_cfg:
            u = str(item.get("url") or "").strip()
            if u and u not in cache_seen:
                cache_seen.add(u)
                merged_cache.append(item)
        _CENTRAL_SOURCES_CACHE[uid] = (now_t, merged_cache)
        _CENTRAL_ATTEMPTED_CACHE[uid] = (now_t, auto_eng_already_attempted, auto_dates_already_attempted, attempted_urls)
    return out


async def check_candidate(
    db,
    university_id,
    name,
    payload,
    source_url,
    *,
    evidence=None,
    fetched_html: str | None = None,
    central_sources: list[dict] | None = None,
):
    from app.models import University
    from .application_source import verify_current_source, verify_html
    methods = {k: v for k, v in (payload.get("extraction_method") or {}).items()
               if not k.startswith("application_")}
    candidate = SimpleNamespace(**{
        **values_of({**payload, "course_name": name}),
        "degree_level": payload.get("degree_level"),
        "category": payload.get("category"),
        "university_id": university_id, "course_website": source_url,
        "course_id": None, "status": "pending",
        "extraction_method": methods, "scrape_warnings": [],
    })
    uni = await db.get(University, university_id)
    uni_cfg = _load_live_uni_config(uni)
    resolved_central = await _resolve_central_sources(
        uni,
        uni_cfg,
        central_sources,
        course_html=fetched_html,
        home=(getattr(uni, "scrape_url", None) or getattr(uni, "website", None) or source_url or "") if uni else (source_url or ""),
    )
    uni_city = _single_campus_city(uni)
    decl_out: dict = {}
    resolved_out: dict = {}
    try:
        if not uni or not source_url:
            raise ValueError("Current official source missing")
        if fetched_html and len(fetched_html.strip()) >= 200:
            # Verify the exact same latest-term HTML page that extraction just
            # fetched (no redundant live HTTP re-fetch or bot-wall 403/429 drift).
            verify_payload = {
                **values_of(candidate),
                "extraction_method": candidate.extraction_method,
                "degree_level": payload.get("degree_level"),
                "category": payload.get("category"),
            }
            merged_ev = list(evidence or [])
            decl_rules = getattr(getattr(uni_cfg, "extraction", None), "declarative_rules", None) if uni_cfg is not None else None
            if decl_rules:
                from .extractors.declarative_yaml import apply_declarative_rules
                d_pay: dict = {}
                d_ev: list[dict] = []
                if apply_declarative_rules(fetched_html, source_url, d_pay, d_ev, decl_rules):
                    verify_payload.update(d_pay)
                    merged_ev.extend(d_ev)
                    decl_out["payload"] = d_pay
            proof = verify_html(
                fetched_html,
                source_url,
                uni.scrape_url or uni.website or source_url,
                verify_payload,
                university_id=university_id,
                candidate_evidence=merged_ev,
                central_sources=resolved_central or None,
                staff_verified_fee=(methods.get("international_fee") == "staff_verified"),
                central_checked=True,
                uni_city=uni_city,
                resolved_out=resolved_out,
            )
        else:
            proof = await asyncio.wait_for(
                verify_current_source(
                    candidate,
                    uni.scrape_url,
                    candidate_evidence=evidence,
                    central_sources=resolved_central or None,
                    uni_config=uni_cfg,
                    declarative_out=decl_out,
                    central_checked=True,
                    uni_city=uni_city,
                    resolved_out=resolved_out,
                ),
                20,
            )
        # Sync any values extracted by freshly loaded declarative YAML rules or
        # resolved central/TBC defaults so candidate values match proof["values"].
        for k, v in {**(decl_out.get("payload") or {}), **resolved_out}.items():
            if hasattr(candidate, k):
                setattr(candidate, k, v)
        # Normalize verified TBC-fee rows onto candidate + signed proof BEFORE returning
        # so stage_course and persist_quarantine persist fee_term="TBC by university"
        # without triggering offering_changed_since_verification on DB write.
        if (
            isinstance(proof, dict)
            and proof.get("bucket") == "staged"
            and getattr(candidate, "international_fee", None) is None
            and getattr(candidate, "fee_term", None) != "TBC by university"
        ):
            candidate.fee_term = "TBC by university"
            _pv = dict(proof.get("values") or {})
            _pv["fee_term"] = "TBC by university"
            proof = sign_proof({**proof, "values": _pv})
        candidate.extraction_method = {**methods, "application_verification": proof}
    except Exception as exc:
        logging.getLogger(__name__).warning("Application source verification held: %s", type(exc).__name__)
        candidate.extraction_method = {**methods, "application_source_failure": {
            "type": type(exc).__name__, "reason": str(exc)[:600],
        }}
    # A failed proof is a hold, never a reason to trust extraction fallbacks.
    return candidate, apply_policy(candidate)


async def persist_quarantine(db, candidate, scrape_job_id, evidence=None):
    from app.models import ScrapedCourse, CourseAuditLog
    from .url_identity import canonical_course_url_key
    key = canonical_course_url_key(candidate.course_website)
    existing = (await db.execute(select(ScrapedCourse).where(
        ScrapedCourse.university_id == candidate.university_id,
        ScrapedCourse.canonical_course_url == key,
        ScrapedCourse.status.in_(("pending", "review", "review_ready", HOLD, EXCLUDED)),
    ).order_by(ScrapedCourse.id).with_for_update())).scalars().all()
    from app.services.eligibility_policy_settings import use_active_policy
    async with use_active_policy(db):
        cand_decision = apply_policy(candidate)
    # Never let a lower-confidence held candidate overwrite or downgrade an
    # already-confirmed pending/review_ready row for the same course URL.
    if cand_decision.get("bucket") == "held":
        confirmed_existing = [r for r in existing if r.status in ("pending", "review_ready")]
        if confirmed_existing:
            return confirmed_existing[0], {
                "bucket": "staged",
                "reason_codes": [],
                "preserved_confirmed_pending": True,
            }
        existing = [r for r in existing if r.status not in ("pending", "review_ready")]
    rows = existing or [ScrapedCourse(
        scrape_job_id=scrape_job_id, university_id=candidate.university_id,
        course_name=candidate.course_name or "Unconfirmed course",
        course_website=candidate.course_website, canonical_course_url=key,
        **{k: v for k, v in values_of(candidate).items() if k != "course_name"},
    )]
    cand_vals = values_of(candidate)
    for row in rows:
        old = row.status
        # Sync non-approved rows' protected values with the freshly verified candidate
        # so re-scraping an existing pending/held row never triggers false
        # offering_changed_since_verification against its own fresh proof.
        if row.status not in {"approved", "published"}:
            for k, v in cand_vals.items():
                if k == "course_name" and not v:
                    continue
                if hasattr(row, k):
                    setattr(row, k, v)
            if getattr(candidate, "degree_level", None) and hasattr(row, "degree_level"):
                row.degree_level = candidate.degree_level
        row.extraction_method = {
            **(row.extraction_method or {}), **candidate.extraction_method,
            "application_candidate": cand_vals,
            "application_candidate_evidence": list(evidence or []),
        }
        async with use_active_policy(db):
            decision = apply_policy(row)
        db.add(row)
        await db.flush()
        if old != row.status:
            db.add(CourseAuditLog(scraped_course_id=row.id, field_key="status",
                action="application_eligibility", old_value=old, new_value=row.status,
                reason=json.dumps(decision, default=str), actor="application_policy"))
    await db.commit()
    return rows[0], decision


async def _upsert_field_evidence(
    db,
    *,
    scraped_course_id: int | None,
    field_key: str,
    source_url: str,
    extraction_method: str,
    snippet: str,
    selected: bool,
    decision_status: str,
    validation_status: str,
    seen: set[tuple[str, str, str]],
) -> None:
    """Insert or update a ``ScrapedFieldEvidence`` row without violating ``scraped_field_evidence_dedup``."""
    from app.models import ScrapedFieldEvidence
    dedup_key = (field_key, extraction_method, source_url)
    if dedup_key in seen:
        return
    seen.add(dedup_key)
    existing = None
    if scraped_course_id is not None:
        try:
            res = await db.execute(
                select(ScrapedFieldEvidence).where(
                    ScrapedFieldEvidence.scraped_course_id == scraped_course_id,
                    ScrapedFieldEvidence.field_key == field_key,
                    ScrapedFieldEvidence.extraction_method == extraction_method,
                    ScrapedFieldEvidence.source_url == source_url,
                ).limit(1)
            )
            if res is not None:
                existing = res.scalar_one_or_none()
        except Exception:
            existing = None
    if existing is not None:
        existing.snippet = snippet
        existing.raw_text = snippet
        existing.selected = selected
        existing.decision_status = decision_status
        existing.validation_status = validation_status
    else:
        db.add(ScrapedFieldEvidence(
            scraped_course_id=scraped_course_id,
            field_key=field_key,
            source_url=source_url,
            snippet=snippet,
            raw_text=snippet,
            extraction_method=extraction_method,
            selected=selected,
            decision_status=decision_status,
            validation_status=validation_status,
        ))


async def verify_row(db, row, home, *, actor, target_fields: set[str] | None = None):
    """Recheck in place; preserve values, conflicts and records without publishing.

    Loads the university's current YAML config fresh from disk so newly auto-applied
    declarative rules take effect immediately without a worker restart, updates
    non-approved row fields extracted by those rules, supersedes stale field evidence,
    and runs ``apply_policy(row)``.
    """
    from sqlalchemy import update
    from app.models import CourseAuditLog, ScrapedCourse, ScrapedFieldEvidence, University
    from .application_policy import apply_policy, dated_source, non_course_info_page
    from .application_source import resolve_dated_source_url, verify_current_source
    old_status = row.status
    # Hard safety guard: never resurrect a retired/rejected row during recheck.
    if old_status == "rejected":
        return {"bucket": "rejected", "reason_codes": [row.rejection_reason or "rejected"], "skipped": True}
    if old_status not in {"approved", "published"} and non_course_info_page(
        getattr(row, "course_website", None), getattr(row, "course_name", None)
    ):
        decision = apply_policy(row)
        db.add(CourseAuditLog(
            scraped_course_id=row.id,
            field_key="status",
            action="non_course_info_page_excluded",
            old_value=old_status,
            new_value=row.status,
            reason="Excluded non-course university information/hub page during verifier recheck",
            actor=actor,
        ))
        await db.commit()
        return decision
    methods = dict(row.extraction_method or {})
    # Resolve old year-suffixed URLs (e.g. -2024 / -2021) to their current
    # canonical course page; retire the old-year duplicate if the canonical
    # page is already pending/approved for this university.
    if dated_source(getattr(row, "course_website", None) or "") and row.status not in {"approved", "published"}:
        resolved_url = await resolve_dated_source_url(row.course_website, home)
        if resolved_url:
            existing_canon = (await db.execute(
                select(ScrapedCourse.id).where(
                    ScrapedCourse.university_id == row.university_id,
                    ScrapedCourse.id != row.id,
                    ScrapedCourse.status.in_(("pending", "review", "review_ready", "approved")),
                    ScrapedCourse.course_website.in_((resolved_url, resolved_url + "/")),
                ).limit(1)
            )).scalar_one_or_none()
            if existing_canon is not None:
                row.status = "rejected"
                row.rejection_reason = "superseded_year_suffixed_duplicate"
                row.eligibility_status = "ineligible"
                row.eligibility_reason = "superseded_year_suffixed_duplicate"
                db.add(CourseAuditLog(
                    scraped_course_id=row.id,
                    field_key="status",
                    action="year_suffixed_duplicate_retired",
                    old_value=old_status,
                    new_value="rejected",
                    reason=f"Resolved {row.course_website} -> {resolved_url} (already present as row {existing_canon})",
                    actor=actor,
                ))
                await db.commit()
                return {"bucket": "rejected", "reason_codes": ["superseded_year_suffixed_duplicate"], "retired_duplicate_of": existing_canon}
            row.course_website = resolved_url
    uni = await db.get(University, row.university_id) if getattr(row, "university_id", None) else None
    uni_cfg = _load_live_uni_config(uni, home=home)
    resolved_central = await _resolve_central_sources(uni, uni_cfg)
    uni_city = _single_campus_city(uni)
    stored_candidate_ev = list(methods.get("application_candidate_evidence") or [])
    decl_out: dict = {}
    resolved_out: dict = {}
    seen_ev: set[tuple[str, str, str]] = set()
    try:
        proof = await asyncio.wait_for(
            verify_current_source(
                row,
                home,
                candidate_evidence=stored_candidate_ev,
                central_sources=resolved_central or None,
                uni_config=uni_cfg,
                declarative_out=decl_out,
                central_checked=True,
                uni_city=uni_city,
                resolved_out=resolved_out,
            ),
            20,
        )
        # Apply declarative rule values and central/TBC resolved defaults to non-approved rows.
        # When target_fields is provided (targeted field repair), strictly restrict writes
        # and evidence updates to the targeted fields (+ their direct companions) so a
        # study_mode/location/fee repair can NEVER overwrite or wipe English fields.
        _allowed_fields: set[str] | None = None
        if target_fields is not None:
            _allowed_fields = set(target_fields)
            if "international_fee" in _allowed_fields:
                _allowed_fields.update({"currency", "fee_term", "fee_year"})
            if _allowed_fields & {"ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking", "english"}:
                _allowed_fields.update({"ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"})
            if "duration" in _allowed_fields:
                _allowed_fields.add("duration_term")
            if "course_location" in _allowed_fields:
                _allowed_fields.add("study_mode")

        decl_payload = {**(decl_out.get("payload") or {}), **resolved_out}
        decl_evidence = list(decl_out.get("evidence") or [])
        if isinstance(proof, dict):
            for _pk in ("international_fee", "ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"):
                if _pk in resolved_out:
                    for _fev in ((proof.get("evidence") or {}).get(_pk) or []):
                        if isinstance(_fev, dict) and _fev.get("promoted") and _fev.get("snippet"):
                            decl_evidence.append({
                                "field_key": _pk,
                                "snippet": _fev.get("snippet"),
                                "source_url": _fev.get("source_url") or row.course_website,
                                "method": _fev.get("method") or (
                                    "central_english_page" if _pk.startswith("ielts_") and _fev.get("source") == "central"
                                    else "central_fee_document" if _fev.get("source") == "central"
                                    else "full_page_evidence"
                                ),
                            })
        if _allowed_fields is not None:
            decl_payload = {k: v for k, v in decl_payload.items() if k in _allowed_fields}
            decl_evidence = [e for e in decl_evidence if str(e.get("field_key") or "") in _allowed_fields]

        if decl_payload and row.status not in {"approved", "published"}:
            _tbc_set = set(proof.get("tbc_fields") or []) if isinstance(proof, dict) else set()
            _allow_null_tbc_keys: set[str] = set()
            if "english" in _tbc_set:
                _allow_null_tbc_keys.update({
                    "ielts_overall", "ielts_listening", "ielts_reading",
                    "ielts_writing", "ielts_speaking",
                })
            if "fee" in _tbc_set:
                _allow_null_tbc_keys.add("international_fee")
            for k, v in decl_payload.items():
                if k == "course_name" and not v:
                    continue
                if k in _allow_null_tbc_keys and "english" in _tbc_set and k.startswith("ielts_"):
                    continue
                if v is None and getattr(row, k, None) is not None and k not in _allow_null_tbc_keys:
                    continue
                if hasattr(row, k):
                    setattr(row, k, v)
            if "ielts_overall" in decl_payload and decl_payload.get("ielts_overall") is not None:
                from .requirement_status import build_requirement_status
                _eng_evs = [
                    {
                        "field_key": e.get("field_key"),
                        "source_url": e.get("source_url") or row.course_website,
                        "snippet": e.get("snippet") or "",
                        "method": e.get("method") or "central_english_page",
                    }
                    for e in decl_evidence
                    if str(e.get("field_key") or "").startswith("ielts_")
                ]
                _eng_url = (_eng_evs[0]["source_url"] if _eng_evs else None) or row.course_website
                _built_rs = build_requirement_status(
                    row,
                    evidence=_eng_evs,
                    source_url=_eng_url,
                    previous=getattr(row, "requirement_status", None),
                )
                methods["requirement_status"] = _built_rs
                if hasattr(row, "requirement_status"):
                    row.requirement_status = _built_rs
                row.scrape_warnings = [
                    w for w in (row.scrape_warnings or [])
                    if str(w) not in {"english_section_detected_scores_blank", "english_tbc"}
                ]
        if isinstance(proof, dict) and "english" in (proof.get("tbc_fields") or []) and row.status not in {"approved", "published"} and (
            _allowed_fields is None or "ielts_overall" in _allowed_fields
        ):
            for _ek in ("ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"):
                if hasattr(row, _ek):
                    setattr(row, _ek, None)
            if hasattr(row, "english_test"):
                row.english_test = None
            _pv_e = dict(proof.get("values") or {})
            for _ek in ("ielts_overall", "ielts_listening", "ielts_reading", "ielts_writing", "ielts_speaking"):
                _pv_e[_ek] = None
            proof = sign_proof({**proof, "values": _pv_e})
        methods["application_verification"] = proof
        if decl_evidence:
            methods["application_candidate_evidence"] = decl_evidence + stored_candidate_ev
            updated_fks = sorted({str(e.get("field_key") or "") for e in decl_evidence if e.get("field_key")})
            if updated_fks and getattr(row, "id", None) is not None:
                await db.execute(
                    update(ScrapedFieldEvidence)
                    .where(
                        ScrapedFieldEvidence.scraped_course_id == row.id,
                        ScrapedFieldEvidence.field_key.in_(updated_fks),
                    )
                    .values(selected=False, decision_status="superseded")
                )
            for item in decl_evidence:
                fk = str(item.get("field_key") or "").strip()
                snip = str(item.get("snippet") or "").strip()
                if not fk or not snip:
                    continue
                await _upsert_field_evidence(
                    db,
                    scraped_course_id=row.id,
                    field_key=fk,
                    source_url=item.get("source_url") or decl_out.get("url") or row.course_website,
                    extraction_method=item.get("method") or "yaml_declarative",
                    snippet=snip,
                    selected=True,
                    decision_status="selected",
                    validation_status="verified" if proof["bucket"] == "staged" else "needs_confirmation",
                    seen=seen_ev,
                )
        decl_fks = {str(e.get("field_key") or "") for e in decl_evidence if e.get("field_key")}
        for key, item in proof.get("evidence", {}).items():
            if key in decl_fks:
                continue
            if not isinstance(item, dict) or not item.get("snippet"):
                continue
            cands = item.get("candidates") or []
            cand_method = (cands[0].get("method") if cands and isinstance(cands[0], dict) else None) or "application.current_offering"
            await _upsert_field_evidence(
                db,
                scraped_course_id=row.id,
                field_key=key,
                source_url=item["source_url"],
                extraction_method=cand_method,
                snippet=item["snippet"],
                selected=proof["bucket"] == "staged",
                decision_status="selected" if proof["bucket"] == "staged" else "needs_review",
                validation_status="verified" if proof["bucket"] == "staged" else "needs_confirmation",
                seen=seen_ev,
            )
    except Exception as exc:
        if _is_bot_wall_or_rate_limit_error(exc) and isinstance(methods.get("application_verification"), dict):
            logging.getLogger(__name__).warning(
                "Application row re-check hit bot wall/rate limit (%s) — treating as non-fatal and preserving existing proof",
                type(exc).__name__,
            )
            methods["application_recheck_deferred"] = {
                "type": type(exc).__name__,
                "reason": str(exc)[:600],
                "non_fatal": True,
            }
            from app.services.eligibility_policy_settings import use_active_policy
            row.extraction_method = methods
            async with use_active_policy(db):
                decision = {**apply_policy(row), "recheck_deferred": True}
            db.add(CourseAuditLog(scraped_course_id=row.id, field_key="status",
                action="application_eligibility_recheck_deferred", old_value=old_status, new_value=row.status,
                reason=json.dumps(decision, default=str), actor=actor))
            return decision
        logging.getLogger(__name__).warning("Application row verification held: %s", type(exc).__name__)
        methods.pop("application_verification", None)
        methods["application_source_failure"] = {"type": type(exc).__name__, "reason": str(exc)[:600]}
    from app.services.eligibility_policy_settings import use_active_policy
    row.extraction_method = methods
    async with use_active_policy(db):
        decision = apply_policy(row)
    db.add(CourseAuditLog(scraped_course_id=row.id, field_key="status",
        action="application_eligibility_recheck", old_value=old_status, new_value=row.status,
        reason=json.dumps(decision, default=str), actor=actor))
    return decision
