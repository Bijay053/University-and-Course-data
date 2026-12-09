"""Enforce the same policy after explicit SQL UPDATE ... RETURNING id repairs."""
import json
from types import SimpleNamespace

from sqlalchemy import inspect, select
from sqlalchemy.orm.attributes import set_committed_value

from app.models import CourseAuditLog, ScrapedCourse
from .application_policy import REVIEW, HOLD, EXCLUDED, apply_policy

STATE_FIELDS = (
    "status", "auto_publish_status", "pub_decision", "decision_score",
    "eligibility_status", "eligibility_reason", "pub_decision_reason",
    "rejection_reason", "extraction_method",
)


async def enforce_updated_rows(db, ids):
    """Use actual post-DML values; never classify SQL strings or touch other rows."""
    table = ScrapedCourse.__table__
    for start in range(0, len(ids), 500):
        with db.no_autoflush:
            rows = (await db.execute(select(table).where(table.c.id.in_(ids[start:start + 500])))).mappings().all()
        for raw in rows:
            if raw["status"] not in REVIEW | {HOLD, EXCLUDED}:
                continue
            row = SimpleNamespace(**raw)
            decision = apply_policy(row)
            changes = {k: getattr(row, k) for k in STATE_FIELDS if getattr(row, k) != raw[k]}
            if not changes:
                continue
            await db.execute(table.update().where(table.c.id == row.id).values(**changes))
            db.add(CourseAuditLog(scraped_course_id=row.id, field_key="status",
                action="application_eligibility", old_value=raw["status"], new_value=row.status,
                reason=json.dumps(decision, default=str), actor="application_policy"))
            for loaded in db.identity_map.values():
                if not isinstance(loaded, ScrapedCourse) or inspect(loaded).identity != (row.id,):
                    continue
                for key, value in changes.items():
                    if not inspect(loaded).attrs[key].history.has_changes():
                        set_committed_value(loaded, key, value)
