"""Mandatory cross-university snapshot replay gate for shared code repairs.

Before any Rung-3 Python code repair can pass validation, every university
that has retained HTML snapshots (excluding the primary university already
tested in full) is replayed in the namespace jail before and after the patch:
- No new extraction errors
- No new malformed/wrong field values
- No dropped eligible courses (full-time, on-campus, international)
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from sqlalchemy import func, select

from app.services.assistant_field_anomalies import LABELS, problem
from app.services.code_repair import sandbox as sandbox_mod

MAX_CROSS_UNIVERSITIES = 25
PAGES_PER_CROSS_UNI = 3
SHARED_GATE_FILES = frozenset({
    "app/services/scraper/application_policy.py",
    "app/services/scraper/application_source.py",
    "app/services/scraper/guards.py",
})


async def find_shared_gate_affected_universities(
    db,
    *,
    exclude_university_id: int | None = None,
    limit: int = 12,
) -> list[dict]:
    """Find universities with recent held/unconfirmed application-policy rows.

    Used when a repair targets a shared gate (e.g. application_policy.py) so one
    cross-university repair covers every affected institution and guarantees all
    of them are included in the cross-university replay gate.
    """
    from sqlalchemy import text
    try:
        async with db.begin_nested():
            rows = (await db.execute(
                text(
                    """
                    SELECT sc.university_id,
                           COALESCE(u.name, 'University ' || sc.university_id::text) AS uni_name,
                           COUNT(DISTINCT sc.id) AS held_count,
                           ARRAY_REMOVE(ARRAY_AGG(DISTINCT r.reason), NULL) AS sample_reasons
                    FROM scraped_courses sc
                    JOIN universities u ON u.id = sc.university_id
                    LEFT JOIN LATERAL jsonb_array_elements_text(
                        CASE
                            WHEN jsonb_typeof(sc.extraction_method -> 'application_eligibility' -> 'reasons') = 'array'
                            THEN sc.extraction_method -> 'application_eligibility' -> 'reasons'
                            ELSE '[]'::jsonb
                        END
                    ) AS r(reason) ON TRUE
                    WHERE sc.status = 'needs_confirmation'
                      AND (:exclude_id IS NULL OR sc.university_id != :exclude_id)
                    GROUP BY sc.university_id, u.name
                    ORDER BY held_count DESC
                    LIMIT :lim
                    """
                ),
                {"exclude_id": exclude_university_id, "lim": limit},
            )).all()
    except Exception:
        return []
    out: list[dict] = []
    for uid, uni_name, held_count, sample_reasons in rows:
        reasons = [str(r) for r in (sample_reasons or []) if r][:6]
        out.append({
            "universityId": int(uid),
            "universityName": str(uni_name),
            "heldCount": int(held_count),
            "sampleReasons": reasons,
        })
    return out


async def collect_cross_university_pages(
    db,
    *,
    exclude_university_id: int,
    inputs: Path,
    max_universities: int = MAX_CROSS_UNIVERSITIES,
    pages_per_uni: int = PAGES_PER_CROSS_UNI,
    priority_university_ids: list[int] | None = None,
) -> list[dict]:
    """Load bounded retained HTML snapshots across every other university with snapshots."""
    from app.models import University
    from app.models.page_snapshot import PageSnapshot
    from app.services.snapshot_store import download_snapshot

    recent_ids = list((await db.execute(
        select(PageSnapshot.university_id)
        .where(
            PageSnapshot.university_id != exclude_university_id,
            PageSnapshot.snapshot_type == "html",
            PageSnapshot.storage_path.is_not(None),
        )
        .group_by(PageSnapshot.university_id)
        .order_by(func.max(PageSnapshot.fetched_at).desc())
        .limit(max_universities)
    )).scalars().all())

    # Guarantee co-affected universities (e.g. shared application_policy.py holds)
    # are placed first in the cross-university replay cohort.
    ordered_ids: list[int] = []
    for uid in (priority_university_ids or []):
        if uid != exclude_university_id and uid not in ordered_ids:
            ordered_ids.append(uid)
    for uid in recent_ids:
        if uid not in ordered_ids:
            ordered_ids.append(uid)
    uni_ids = ordered_ids[:max_universities]

    if not uni_ids:
        return []

    unis = {
        u.id: u
        for u in (await db.execute(select(University).where(University.id.in_(uni_ids)))).scalars()
    }
    entries: list[dict] = []
    cross_dir = inputs / "cross"
    cross_dir.mkdir(exist_ok=True)

    for uid in uni_ids:
        uni = unis.get(uid)
        if not uni or not (uni.scrape_url or uni.website):
            continue
        snaps = (await db.execute(
            select(PageSnapshot)
            .where(
                PageSnapshot.university_id == uid,
                PageSnapshot.snapshot_type == "html",
                PageSnapshot.storage_path.is_not(None),
                PageSnapshot.course_url.is_not(None),
            )
            .order_by(PageSnapshot.fetched_at.desc())
            .limit(pages_per_uni * 3)
        )).scalars().all()
        pages, seen = [], set()
        for snap in snaps:
            if len(pages) >= pages_per_uni:
                break
            if not snap.course_url or snap.course_url in seen:
                continue
            raw = await download_snapshot(snap.storage_path)
            if not raw or b"<" not in raw[:5000]:
                continue
            seen.add(snap.course_url)
            key = f"u{uid}_p{len(pages)}"
            path = cross_dir / f"{key}.html"
            path.write_text(raw.decode("utf-8", errors="replace"), encoding="utf-8")
            pages.append({"key": key, "url": snap.course_url, "html_path": str(path)})
        if pages:
            entries.append({
                "university": {
                    "id": uni.id,
                    "name": uni.name,
                    "scrape_url": uni.scrape_url or uni.website or "",
                    "scrape_config": uni.scrape_config,
                },
                "pages": pages,
            })
    return entries


def run_cross_replay(box, entries: list[dict], fields: list[str], out_path: Path) -> dict:
    """Copy cross-university HTML inputs into the sandbox and run cross_replay."""
    if not entries:
        return {"universities": [], "skipped": False, "empty": True}
    inputs = box.base / "cross_inputs"
    inputs.mkdir(exist_ok=True)
    os.chmod(inputs, 0o755)
    local_entries = []
    for entry in entries:
        local_pages = []
        for page in entry["pages"]:
            target = inputs / Path(page["html_path"]).name
            shutil.copyfile(page["html_path"], target)
            os.chmod(target, 0o644)
            local_pages.append({"key": page["key"], "url": page["url"], "html_path": str(target)})
        local_entries.append({"university": entry["university"], "pages": local_pages})
    spec = {"universities": local_entries, "fields": fields, "page_timeout": 45}
    spec_path = inputs / "cross_spec.json"
    spec_path.write_text(json.dumps(spec, default=str))
    os.chmod(spec_path, 0o644)
    result = sandbox_mod.run(
        box, ["cross_replay", str(spec_path), "{scratch}/cross_result.json"],
        timeout=900, outputs=("cross_result.json",),
    )
    raw = result["files"].get("cross_result.json")
    if result["code"] != 0 or raw is None:
        raise RuntimeError("Cross-university sandbox replay failed: " + result["output"][-1200:])
    out_path.write_bytes(raw)
    data = json.loads(raw)
    data["isolation"] = result["isolation"]
    return data


def evaluate_cross_replay(
    field: str,
    baseline: dict | None,
    patched: dict | None,
    *,
    required: bool = True,
) -> dict:
    """Compare cross-university replay results; fail closed on any regression or dropped eligible course."""
    if required and (baseline is None or patched is None):
        return {
            "passed": False,
            "universitiesChecked": 0,
            "pagesReplayed": 0,
            "droppedEligible": 0,
            "newWrongValues": 0,
            "regressions": ["Cross-university replay gate did not run."],
        }
    base_unis = {u["universityId"]: u for u in (baseline or {}).get("universities", [])}
    patch_unis = {u["universityId"]: u for u in (patched or {}).get("universities", [])}

    regressions: list[str] = []
    pages_replayed = 0
    dropped_eligible = 0
    new_wrong = 0
    improvements = 0

    for uid, base_u in base_unis.items():
        name = base_u.get("universityName") or f"University {uid}"
        patch_u = patch_unis.get(uid) or {}
        if patch_u.get("configError") and not base_u.get("configError"):
            regressions.append(f"{name}: config failed to load after patch ({patch_u['configError'][:120]})")
            continue
        base_pages = {p["key"]: p for p in base_u.get("pages", [])}
        patch_pages = {p["key"]: p for p in patch_u.get("pages", [])}
        for key, bp in base_pages.items():
            pages_replayed += 1
            ap = patch_pages.get(key) or {}
            if ap.get("error") and not bp.get("error"):
                regressions.append(f"{name} ({bp.get('url')}): extraction newly failed ({ap['error'][:120]})")
                if bp.get("eligible"):
                    dropped_eligible += 1
                continue
            if bp.get("error"):
                continue
            if bp.get("eligible") and ap.get("eligible") is False:
                dropped_eligible += 1
                regressions.append(f"{name} ({bp.get('url')}): eligible course would be dropped")
            bv, av = bp.get("values") or {}, ap.get("values") or {}
            for col in sorted(set(bv) | set(av)):
                old, new = bv.get(col), av.get(col)
                if old == new:
                    continue
                old_bad = problem(col, old) if col in LABELS else None
                new_bad = problem(col, new) if col in LABELS else None
                if new_bad and not old_bad:
                    new_wrong += 1
                    regressions.append(
                        f"{name} ({bp.get('url')}): {col} newly became malformed ({new_bad}: {new!r})"
                    )
                elif col != field and old not in (None, "", []) and new in (None, "", []):
                    new_wrong += 1
                    regressions.append(
                        f"{name} ({bp.get('url')}): {col} regressed from {old!r} to empty"
                    )
                elif old_bad and not new_bad:
                    improvements += 1

    return {
        "passed": not regressions,
        "universitiesChecked": len(base_unis),
        "pagesReplayed": pages_replayed,
        "droppedEligible": dropped_eligible,
        "newWrongValues": new_wrong,
        "improvements": improvements,
        "regressions": regressions[:20],
    }
