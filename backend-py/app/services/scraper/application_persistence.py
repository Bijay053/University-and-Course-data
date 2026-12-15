"""Audited preservation of application holds and source-verified candidate checks."""
import asyncio
import json
import logging
from types import SimpleNamespace

from sqlalchemy import select

from .application_policy import HOLD, EXCLUDED, PROTECTED, apply_policy, values_of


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


async def _resolve_central_sources(uni, uni_cfg, supplied: list[dict] | None = None) -> list[dict]:
    """Return official central English/fees/dates HTML sources (cached per university)."""
    out: list[dict] = [s for s in (supplied or []) if isinstance(s, dict) and s.get("url") and s.get("html")]
    if out or uni is None:
        return out
    import time
    uid = getattr(uni, "id", None)
    now_t = time.monotonic()
    if uid is not None and uid in _CENTRAL_SOURCES_CACHE:
        ts, cached = _CENTRAL_SOURCES_CACHE[uid]
        if now_t - ts < _CENTRAL_SOURCES_TTL_S:
            return list(cached)

    # Collect configured central URLs from uni.scrape_config + uni_cfg
    urls: list[tuple[str, str]] = []
    seen_u: set[str] = set()

    def _add(kind: str, u: object):
        s = str(u or "").strip()
        if s.startswith(("http://", "https://")) and s not in seen_u:
            seen_u.add(s)
            urls.append((kind, s))

    sc = getattr(uni, "scrape_config", None) or {}
    if isinstance(sc, dict):
        up = sc.get("uniPages") or sc.get("uni_pages") or {}
        if isinstance(up, dict):
            _add("english", up.get("requirementsPage") or up.get("entryPage"))
            _add("fees", up.get("feePage") or up.get("feesPage"))
        rec = sc.get("recipe") or {}
        if isinstance(rec, dict):
            ar = rec.get("audience_recipe") or {}
            if isinstance(ar, dict):
                _add("english", (ar.get("english") or {}).get("central_page"))
                _add("fees", (ar.get("fees") or {}).get("central_page"))
    if uni_cfg is not None:
        ext = getattr(uni_cfg, "extraction", None)
        eng = getattr(ext, "english", None) if ext else None
        fees = getattr(ext, "fees", None) if ext else None
        if eng:
            _add("english", getattr(eng, "central_page", None))
            _add("english", getattr(eng, "ug_central_page", None))
            _add("english", getattr(eng, "pg_central_page", None))
        if fees:
            _add("fees", getattr(fees, "central_page", None))

    if urls:
        from .http_fetcher import fetch_html
        for kind, u in urls[:4]:
            try:
                html = await asyncio.wait_for(fetch_html(u), timeout=15)
                if html and len(html) >= 200:
                    out.append({"kind": kind, "url": u, "html": html})
            except Exception:
                continue

    if uid is not None:
        _CENTRAL_SOURCES_CACHE[uid] = (now_t, list(out))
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
    resolved_central = await _resolve_central_sources(uni, uni_cfg, central_sources)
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


async def verify_row(db, row, home, *, actor):
    """Recheck in place; preserve values, conflicts and records without publishing.

    Loads the university's current YAML config fresh from disk so newly auto-applied
    declarative rules take effect immediately without a worker restart, updates
    non-approved row fields extracted by those rules, supersedes stale field evidence,
    and runs ``apply_policy(row)``.
    """
    from sqlalchemy import update
    from app.models import CourseAuditLog, ScrapedCourse, ScrapedFieldEvidence, University
    from .application_policy import dated_source
    from .application_source import resolve_dated_source_url, verify_current_source
    old_status = row.status
    # Hard safety guard: never resurrect a retired/rejected row during recheck.
    if old_status == "rejected":
        return {"bucket": "rejected", "reason_codes": [row.rejection_reason or "rejected"], "skipped": True}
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
        decl_payload = {**(decl_out.get("payload") or {}), **resolved_out}
        decl_evidence = decl_out.get("evidence") or []
        if decl_payload and row.status not in {"approved", "published"}:
            for k, v in decl_payload.items():
                if k == "course_name" and not v:
                    continue
                if hasattr(row, k):
                    setattr(row, k, v)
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
        logging.getLogger(__name__).warning("Application row verification held: %s", type(exc).__name__)
        methods.pop("application_verification", None)
        methods["application_source_failure"] = {"type": type(exc).__name__, "reason": str(exc)[:600]}
    row.extraction_method = methods
    decision = apply_policy(row)
    db.add(CourseAuditLog(scraped_course_id=row.id, field_key="status",
        action="application_eligibility_recheck", old_value=old_status, new_value=row.status,
        reason=json.dumps(decision, default=str), actor=actor))
    return decision
