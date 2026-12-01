from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from fastapi import HTTPException

from app.models import ScrapedCourse, ScrapedFieldEvidence, CourseAuditLog
from app.models.user import User
from app.models.scrape_assistant import ScrapeAssistantThread
from app.services import scrape_assistant as service, assistant_english_restoration as restore
from app.routers.scrape_assistant import confirm_action, ConfirmBody
from tests.test_scrape_prompt_assistant import store, assistant_postgres  # noqa: F401

REPAIR = "fix-11111111-2222-3333-4444-555555555555"
PROMPT = "Restore unsupported English scores from repair " + REPAIR


@pytest.mark.parametrize("prompt", [
    "Do not " + PROMPT, "Preview " + PROMPT, "Read-only: " + PROMPT,
    PROMPT + " and publish", PROMPT + " set all fees to zero",
    "Restore unsupported English scores from repair ../../file",
])
def test_restoration_never_drops_qualifiers_or_accepts_client_scores(prompt):
    assert restore.requested(prompt) is None


def test_protected_snapshot_is_required():
    assert restore.requested(PROMPT) == REPAIR
    with pytest.raises(ValueError):
        restore.load_manifest("../../file")


async def prepare(store, monkeypatch):
    async with store() as db:
        first = await db.get(ScrapedCourse, 1)
        first.ielts_overall = 6
        first.international_fee = 12345
        db.add(ScrapedCourse(id=2, university_id=1, scrape_job_id="source", status="pending",
                             course_name="Second course", course_website="https://www.example.edu/two",
                             ielts_overall=6, international_fee=54321))
        db.add(User(id=7, email="restore-fixture@example.test", password_hash="fixture",
                    is_super_admin=True, is_active=True))
        thread = ScrapeAssistantThread(id="restore", job_id="source", actor_id=7, turn_id="turn",
            status="queued", phase="", messages=[{"role": "user", "turnId": "turn",
            "createdAt": service.now().isoformat(), "content": PROMPT, "autoRun": True}])
        db.add(thread)
        await db.flush()
        targets = []
        for identifier in [1, 2]:
            row = await db.get(ScrapedCourse, identifier)
            proof = ScrapedFieldEvidence(scraped_course_id=identifier, field_key="ielts_overall",
                normalized_value="6.0", extraction_method="uni_config:english_default",
                snippet="institutional default from per-uni YAML: ielts_overall=6.0",
                source_url=row.course_website, confidence=.4, selected=True,
                validation_status="unverified")
            db.add(proof)
            await db.flush()
            await db.refresh(row)
            await db.refresh(proof)
            targets.append({"id": identifier, "field": "ielts_overall", "before": 6.5,
                "after": 6, "url": row.course_website, "version": service.row_version(row),
                "evidenceVersion": restore.evidence_version(service, [proof])})
        manifest = {"schema": 1, "sourceRepairJobId": REPAIR, "actorId": 7,
                    "universityId": 1, "reviewJobId": "source", "targets": targets}
        await db.commit()
    restore.validate_manifest(manifest, REPAIR)
    monkeypatch.setattr(restore, "load_manifest", lambda repair: deepcopy(manifest))
    monkeypatch.setattr(service, "_investigate", AsyncMock(side_effect=AssertionError("No model call")))
    await service.investigate("restore", "turn")
    async with store() as db:
        thread = await db.get(ScrapeAssistantThread, "restore")
        assert thread.status == "ready", thread.error
        assert thread.messages[-1]["actions"], thread.messages[-1]
        action = deepcopy(thread.messages[-1]["actions"][0])
        assert action["requiresConfirmation"] and action["courseCount"] == 2
        return action, manifest


@pytest.mark.asyncio
async def test_signed_in_confirmation_restores_only_scores_audits_and_reads_back(store, monkeypatch):
    action, _ = await prepare(store, monkeypatch)
    async with store() as db:
        await confirm_action("source", action["id"], ConfirmBody(confirm=True), db, {"id": 7})
        # Repeated confirmation must not create duplicate evidence or audit.
        await confirm_action("source", action["id"], ConfirmBody(confirm=True), db, {"id": 7})
        rows = (await db.execute(select(ScrapedCourse).order_by(ScrapedCourse.id))).scalars().all()
        assert [r.ielts_overall for r in rows] == [6.5, 6.5]
        assert [float(r.international_fee) for r in rows] == [12345, 54321]
        assert all(r.status == "pending" and r.extraction_method["ielts_overall"] == restore.METHOD for r in rows)
        audits = (await db.execute(select(CourseAuditLog).where(
            CourseAuditLog.action == "assistant_english_score_restore"))).scalars().all()
        assert len(audits) == 2 and all(json.loads(a.old_value) == 6 and json.loads(a.new_value) == 6.5 for a in audits)
        proofs = (await db.execute(select(ScrapedFieldEvidence).where(
            ScrapedFieldEvidence.selected.is_(True)))).scalars().all()
        assert len(proofs) == 2
        assert all(p.extraction_method == restore.METHOD and p.confidence == 0
                   and p.source_url is None and p.validation_status == "unverified" for p in proofs)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["row", "status", "evidence", "verified", "snapshot", "scope"])
async def test_stale_or_changed_batch_is_rejected_atomically(store, monkeypatch, change):
    action, manifest = await prepare(store, monkeypatch)
    async with store() as db:
        row = await db.get(ScrapedCourse, 2)
        if change == "row":
            row.international_fee = 999
        elif change == "status":
            row.status = "approved"
        elif change in {"evidence", "verified"}:
            proof = (await db.execute(select(ScrapedFieldEvidence).where(
                ScrapedFieldEvidence.scraped_course_id == 2))).scalars().one()
            proof.snippet = "IELTS Academic overall 6.0 is required."
            if change == "verified":
                proof.extraction_method, proof.confidence = "english.course_owned", .95
                manifest["targets"][1]["evidenceVersion"] = restore.evidence_version(service, [proof])
                action["_englishRestoration"]["digest"] = service.fingerprint(manifest)
        elif change == "snapshot":
            manifest["targets"][0]["before"] = 7
        else:
            action["courseScope"] = action["courseScope"][:1]
        await db.commit()
        with pytest.raises(ValueError):
            await restore.apply(service, db, action, "source", 1, 7)
        await db.rollback()
        rows = (await db.execute(select(ScrapedCourse))).scalars().all()
        assert all(r.ielts_overall == 6 for r in rows)
        assert not (await db.execute(select(CourseAuditLog))).scalars().all()


@pytest.mark.asyncio
async def test_other_account_university_review_and_confirmation_are_fenced(store, monkeypatch):
    action, _ = await prepare(store, monkeypatch)
    async with store() as db:
        for review, university, actor in [("elsewhere", 1, 7), ("source", 2, 7), ("source", 1, 8)]:
            with pytest.raises(ValueError):
                await restore.apply(service, db, action, review, university, actor)
        with pytest.raises(HTTPException) as exc:
            await confirm_action("source", action["id"], ConfirmBody(confirm=False), db, {"id": 7})
        assert exc.value.status_code == 422


@pytest.mark.parametrize("mutation", [
    lambda m: m["targets"].append(deepcopy(m["targets"][0])),
    lambda m: m["targets"][0].update(field="international_fee"),
    lambda m: m["targets"][0].update(before=float("nan")),
    lambda m: m["targets"][0].update(before=True),
    lambda m: m.update(sourceRepairJobId="another-repair"),
])
def test_manifest_is_only_a_unique_valid_english_restoration(mutation):
    manifest = {"schema": 1, "sourceRepairJobId": REPAIR, "actorId": 7, "universityId": 1,
                "reviewJobId": "source", "targets": [{"id": 1, "field": "ielts_overall",
                "before": 6.5, "after": 6, "url": "https://www.example.edu/one",
                "version": "fence", "evidenceVersion": "proof-fence"}]}
    mutation(manifest)
    with pytest.raises(ValueError):
        restore.validate_manifest(manifest, REPAIR)
