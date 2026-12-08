"""Turn a cleanup that repeats across a review into a per-university rule.

The review-wide bug repair (:mod:`assistant_field_anomalies`) cleans stored
values such as ``Sep 2027 - Worcester`` -> ``Worcester``. Without a rule the
next scrape of that university brings the same pattern back. When one cleanup
shape repeats on at least ``MIN_ROWS`` rows, this module:

1. picks a candidate from a fixed library of narrow location patterns (no
   model-written regex);
2. replays it over every stored location in the review: each flagged row must
   become exactly its cleaned value and every clean row must stay unchanged;
3. replays the current location extractor on retained source pages for
   flagged and clean rows: clean results must stay unchanged, malformed
   results reproduced from the page must become the cleaned value, at least
   one affected course's page must replay, and any failed or timed-out replay
   blocks the rule (unchecked is never treated as passed);
4. only then (and only for accounts opted into automatic pending work) saves
   ``extraction.text_cleaning.location.final_strip_patterns`` through the
   fenced config-repair writer, verifies the reloaded effective config, and
   records an audit-only ``ai_repair_audits`` entry in the same transaction,
   so the rule and its audit commit together or not at all.

The rule changes future scrapes only; no course is approved or published.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import uuid
from datetime import datetime, timezone

from app.services.assistant_field_anomalies import cleaned as cleaned_value, location_problem
from app.services.scraper.recipe_rules import strip_location_value

log = logging.getLogger(__name__)

MIN_ROWS = 3
MAX_FLAGGED_PAGES = 8
MAX_CLEAN_PAGES = 8
CONFIG_PATH = "extraction.text_cleaning.location.final_strip_patterns"

_SEP = r"[-–—:|,/]+"
_DATE = r"(?:[a-z]{1,9}\.?\s+)?(?:\d{1,2}(?:st|nd|rd|th)?\s+)?(?:19|20)\d\d"
# Narrow, reviewed shapes only. Each is replayed before it can be proposed.
CANDIDATES = [
    ("leading start date", r"^\W*" + _DATE + r"\s*" + _SEP + r"\s*"),
    ("trailing start date", r"\s*" + _SEP + r"\s*" + _DATE + r"\W*$"),
    ("bracketed start date", r"\s*\(\s*" + _DATE + r"\s*\)"),
    ("leading intake label", r"^\s*(?:start(?:s|ing)?\s+dates?|intakes?|commenc\w+)\s*[:\-–—|]\s*"),
]


def _strip(value, patterns):
    return strip_location_value(value, patterns) if isinstance(value, str) else value


def stored_replay(samples, pattern):
    """Replay one pattern over every stored location in the review (pure)."""
    fixed, also_fixed, cleared, unchanged, failures = [], [], [], 0, []
    for row in samples:
        value = row.get("location")
        if not isinstance(value, str) or not value.strip():
            continue
        after = _strip(value, [pattern])
        if location_problem(value):
            target = cleaned_value("course_location", value)
            if after == value:
                continue  # another kind of problem; this rule does not touch it
            item = {"id": row["id"], "name": row.get("name"), "url": row.get("url"),
                    "value": value, "cleaned": after}
            if target is not None:
                if after == target:
                    fixed.append(item)
                else:
                    failures.append(f"{row.get('name')}: {value!r} would become {after!r}, "
                                    f"not the reviewed cleanup {target!r}")
            elif not after:
                cleared.append(item)  # nothing but the noise: blank, never counted as a fix
            elif location_problem(after) or not _deletion_only(value, after):
                failures.append(f"{row.get('name')}: {value!r} would become {after!r}")
            else:
                also_fixed.append(item)
        elif after != value:
            failures.append(f"{row.get('name')} (clean): {value!r} would change to {after!r}")
        else:
            unchanged += 1
    return {"fixed": fixed, "alsoFixed": also_fixed, "cleared": cleared,
            "unchanged": unchanged, "failures": failures}


def _deletion_only(before, after):
    import re
    return set(re.findall(r"\w+", after.casefold())) <= set(re.findall(r"\w+", before.casefold()))


def choose_rule(samples, existing=()):
    """Best library pattern whose stored-value replay passes on >= MIN_ROWS rows."""
    best = None
    for label, pattern in CANDIDATES:
        if pattern in existing:
            continue
        result = stored_replay(samples, pattern)
        if result["failures"] or len(result["fixed"]) < MIN_ROWS:
            continue
        if not best or len(result["fixed"]) > len(best["stored"]["fixed"]):
            best = {"label": label, "pattern": pattern, "stored": result}
    return best


def evaluate_pages(pages, pattern, baseline_patterns=()):
    """Judge retained-page replays (pure). ``pages`` carry the extractor output."""
    report = {"checked": 0, "checkedFlagged": 0, "reproducedFixed": 0, "unchangedClean": 0,
              "notReproduced": 0, "unchecked": [], "failures": []}
    for page in pages:
        if page.get("error") or "extracted" not in page:
            # A failed or timed-out replay is unchecked, never a pass.
            report["unchecked"].append(f"{page.get('name')}: {page.get('error') or 'no replay result'}")
            continue
        report["checked"] += 1
        report["checkedFlagged"] += page["role"] == "flagged"
        base = _strip(page["extracted"], list(baseline_patterns))
        after = _strip(base, [pattern])
        if page["role"] == "flagged" and base == page["stored"]:
            if after == page["cleaned"]:
                report["reproducedFixed"] += 1
            else:
                report["failures"].append(
                    f"{page['name']}: its stored page still yields {after!r}, not {page['cleaned']!r}")
            continue
        if isinstance(base, str) and location_problem(base):
            # Already malformed on the page, but not the stored value: nothing
            # clean can be harmed and nothing reproduced can be judged.
            report["notReproduced"] += 1
            continue
        if after != base:
            report["failures"].append(
                f"{page['name']} (clean on its stored page): {base!r} would change to {after!r}")
        elif page["role"] == "clean":
            report["unchangedClean"] += 1
        else:
            report["notReproduced"] += 1
    return report


def _extract_location_sync(html, url, cfg):
    from app.services.scraper.config.context import set_uni_config
    from app.services.scraper.extractors.location import extract
    set_uni_config(cfg)  # this worker thread's copied context only
    results = asyncio.run(extract(html, url))
    return results[0].value if results else None


async def retained_pages(db, university_id, job_id, samples, fixed, cfg):
    """Replay the current location extractor on retained HTML for flagged + clean rows."""
    from app.services.code_repair.workflow import _retained_page
    fixed_ids = {item["id"]: item for item in fixed}
    flagged = [r for r in samples if r["id"] in fixed_ids and r.get("url")][:MAX_FLAGGED_PAGES]
    clean = [r for r in samples if r.get("url") and isinstance(r.get("location"), str)
             and r["location"].strip() and not location_problem(r["location"])]
    pages, seen = [], set()

    async def add(row, role, limit):
        if sum(p["role"] == role for p in pages) >= limit or row["url"] in seen:
            return
        snap, html = await _retained_page(db, university_id, row["url"], job_id)
        if not snap:
            return
        seen.add(row["url"])
        page = {"role": role, "id": row["id"], "name": row.get("name"), "url": row["url"],
                "snapshotId": snap.id, "stored": row["location"],
                "cleaned": fixed_ids[row["id"]]["cleaned"] if role == "flagged" else row["location"]}
        try:
            page["extracted"] = await asyncio.wait_for(
                asyncio.to_thread(_extract_location_sync, html, row["url"], cfg), timeout=30)
        except Exception as exc:  # noqa: BLE001 - a replay error is reported, never a pass
            page["error"] = f"{type(exc).__name__}: {exc}"[:200]
        pages.append(page)

    for row in flagged:
        await add(row, "flagged", MAX_FLAGGED_PAGES)
    for row in clean:
        if sum(p["role"] == "clean" for p in pages) >= MAX_CLEAN_PAGES:
            break
        await add(row, "clean", MAX_CLEAN_PAGES)
    return pages


def _load_config(university, scrape_config):
    """The same hostname-derived config a production scrape of this university loads."""
    from urllib.parse import urlparse
    from app.services.scraper.config import get_config_for_host
    return get_config_for_host(
        hostname=(urlparse(university.scrape_url or "").netloc or "").lower(),
        name=university.name, scrape_url=university.scrape_url,
        university_id=university.id, db_scrape_config=scrape_config or {},
        create_missing_stub=False,
    )


async def _actor_may_save(db, thread_id, turn_id, run_id):
    from sqlalchemy import select
    from app.models.scrape_assistant import ScrapeAssistantThread
    from app.models.user import User
    from app.permissions import user_has_permission
    from app.routers.auth import _payload_for, _perm_keys
    thread = (await db.execute(select(ScrapeAssistantThread).where(
        ScrapeAssistantThread.id == thread_id, ScrapeAssistantThread.turn_id == turn_id,
        ScrapeAssistantThread.run_id == run_id, ScrapeAssistantThread.status == "researching",
    ))).scalar_one_or_none()
    if not thread:
        return None
    actor = await db.get(User, thread.actor_id)
    if not actor or not actor.is_active or not user_has_permission(
            _payload_for(actor, _perm_keys(actor)), "scraping.trigger"):
        return None
    return thread


async def save_rule(db, *, university, snapshot, patterns_after, pattern, evidence):
    """Fenced write of the rule and its audit in ONE transaction.

    Nothing is committed until the reloaded config is verified and the audit
    row is inserted, so failure or cancellation at any point (including the
    assistant's research deadline) leaves neither an unaudited rule nor an
    orphan audit: the uncommitted transaction is simply rolled back.
    """
    from sqlalchemy import text
    from app.services.scraper.ai_repair_agent import (
        NON_RUN_AUDIT_PREFIX, _apply_to_db, _merge_repair_patch)
    patch = {"extraction": {"text_cleaning": {"location": {"final_strip_patterns": patterns_after}}}}
    try:
        before = await _apply_to_db(university.id, patch, db, expected_config=snapshot, commit=False)
        applied = dict(before)
        applied["_prev_admin_config"] = before.get("admin_config") or {}
        applied["admin_config"] = _merge_repair_patch(before.get("admin_config") or {}, patch)
        effective = _load_config(university, applied)
        if pattern not in effective.extraction.text_cleaning.location.final_strip_patterns:
            raise RuntimeError("The saved rule is not active in the reloaded configuration.")
        session_id = NON_RUN_AUDIT_PREFIX + uuid.uuid4().hex
        await db.execute(text(
            "INSERT INTO ai_repair_audits (session_id, scrape_job_id, university_id, status, evidence) "
            "VALUES (:sid, :job, :uid, 'applied', CAST(:evidence AS JSONB))"),
            {"sid": session_id, "job": evidence["jobId"], "uid": university.id,
             "evidence": json.dumps(evidence)})
        await db.commit()
        return session_id
    except BaseException:
        # Covers CancelledError too. Shield so cancellation cannot skip it.
        await asyncio.shield(db.rollback())
        raise


async def learn(service, thread_id, turn_id, run_id, ctx, found, actor_auto):
    """Propose (and, for automatic accounts, save) a rule for a repeated cleanup.

    Returns ``None`` when no cleanup repeats; otherwise a dict with ``status``
    (``saved``/``proposed``/``rejected``/``exists``) and a chat ``note``.
    """
    repeated = [i for i in found if i["field"] == "course_location" and i.get("cleaned") is not None]
    if len(repeated) < MIN_ROWS:
        return None
    from app.models import University
    async with service.AsyncSessionLocal() as db:
        university = await db.get(University, ctx["university_id"])
        if not university:
            return None
        snapshot = dict(university.scrape_config or {})
        cfg = _load_config(university, snapshot)
        existing = list(cfg.extraction.text_cleaning.location.final_strip_patterns)
        rule = choose_rule(ctx["samples"], existing)
        if not rule:
            covered = [p for _, p in CANDIDATES if p in existing
                       and len(stored_replay(ctx["samples"], p)["fixed"]) >= MIN_ROWS]
            if covered:
                return {"status": "exists", "note": (
                    "A saved location rule for this university already removes this pattern on "
                    "future scrapes; these rows predate it.")}
            return {"status": "rejected", "note": (
                f"The same location cleanup repeated on {len(repeated)} courses, but no narrow rule "
                "reproduced every cleanup without changing a clean location, so no rule was proposed.")}
        stored = rule["stored"]
        pages = await retained_pages(db, university.id, ctx["job"]["id"], ctx["samples"],
                                     stored["fixed"], cfg)
        report = evaluate_pages(pages, rule["pattern"], existing)
        rows = len(stored["fixed"])
        extra = ""
        if stored["alsoFixed"]:
            extra += f", {len(stored['alsoFixed'])} more malformed locations lose only the same noise"
        if stored["cleared"]:
            extra += (f", {len(stored['cleared'])} locations that contain nothing but this noise "
                      "would be left blank")
        summary = (f"{rows} flagged locations become exactly their cleaned value{extra}, and "
                   f"{stored['unchanged']} clean locations stay unchanged; on "
                   f"{report['checked']} retained source pages, {report['reproducedFixed']} reproduced "
                   f"errors are fixed and {report['unchangedClean']} clean results are unchanged")
        if report["failures"] or report["unchecked"] or not report["checkedFlagged"]:
            why = (report["failures"][0] if report["failures"]
                   else f"{len(report['unchecked'])} retained source page replay(s) failed or timed out "
                        f"({report['unchecked'][0]}), so they are unchecked" if report["unchecked"]
                   else "no retained source page of an affected course could be replayed")
            return {"status": "rejected", "rule": rule["label"], "replay": report, "note": (
                f"A per-university rule to remove the {rule['label']} was considered but not proposed: {why}.")}
        if not actor_auto:
            return {"status": "proposed", "rule": rule["label"], "pattern": rule["pattern"],
                    "replay": report, "note": (
                        f"Proposed rule: remove the {rule['label']} from this university's locations on "
                        f"future scrapes. Replay: {summary}. It was not saved because this account is "
                        "not set up for automatic changes; an administrator can enable that.")}
        thread = await _actor_may_save(db, thread_id, turn_id, run_id)
        if not thread:
            return {"status": "proposed", "rule": rule["label"], "pattern": rule["pattern"],
                    "replay": report, "note": (
                        f"Proposed rule: remove the {rule['label']} from future locations. It was not saved "
                        "because this request was superseded or edit permission changed.")}
        after = existing + [rule["pattern"]]
        evidence = {
            "kind": "assistant_cleanup_rule", "jobId": ctx["job"]["id"], "threadId": thread_id,
            "actorId": thread.actor_id, "configPath": CONFIG_PATH,
            "rule": rule["label"], "pattern": rule["pattern"], "before": existing, "after": after,
            "storedReplay": {"fixed": stored["fixed"][:50], "fixedCount": rows,
                             "alsoFixed": stored["alsoFixed"][:50], "cleared": stored["cleared"][:50],
                             "unchangedClean": stored["unchanged"]},
            "retainedReplay": {k: report[k] for k in ("checked", "checkedFlagged", "reproducedFixed",
                                                       "unchangedClean", "notReproduced")}
                              | {"pages": [{k: p.get(k) for k in ("role", "id", "url", "snapshotId",
                                                                  "extracted", "error")} for p in pages]},
            "savedAt": datetime.now(timezone.utc).isoformat(),
        }
        try:
            audit_id = await save_rule(db, university=university, snapshot=snapshot,
                                       patterns_after=after, pattern=rule["pattern"], evidence=evidence)
        except Exception as exc:  # noqa: BLE001 - reported, never silently claimed as saved
            log.warning("assistant cleanup rule not saved for university %s: %s",
                        ctx["university_id"], exc)
            return {"status": "proposed", "rule": rule["label"], "pattern": rule["pattern"],
                    "replay": report, "note": (
                        f"Proposed rule: remove the {rule['label']} from future locations. Replay passed "
                        f"({summary}), but it was not saved: {str(exc)[:200]}")}
    return {"status": "saved", "rule": rule["label"], "pattern": rule["pattern"], "replay": report,
            "auditId": audit_id, "note": (
                f"Saved a per-university rule so future scrapes remove the {rule['label']} from "
                f"locations. Replay before saving: {summary}. The change is recorded in the repair audit.")}
