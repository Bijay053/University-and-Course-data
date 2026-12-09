"""Deterministic eligibility reads; never turn an explanation into a repair."""
import re

from sqlalchemy import select

from app.models import ScrapedCourse
from app.services.application_review import list_review, serialize


async def handle(service, thread_id, turn_id, run_id, ctx, prompt):
    text = prompt.strip().rstrip(".?!")
    why = re.fullmatch(r"why (?:was|is) (.+?) (excluded|held|on hold)", text, re.I)
    listing = (re.match(r"^(?:please\s+)?(?:show|list|count|how many)\b", text, re.I)
               and re.search(r"\b(?:on hold|needs confirmation|held courses)\b", text, re.I))
    if not why and not listing:
        return False
    if re.search(r"\b(?:and|then|also)\s+(?:fix|repair|add|remove|approve|publish)\b", text, re.I):
        return False
    async with service.AsyncSessionLocal() as db:
        if why:
            from app.services.assistant_course_names import name_predicate
            rows = (await db.execute(select(ScrapedCourse).where(
                ScrapedCourse.university_id == ctx["university_id"],
                name_predicate(ScrapedCourse.course_name, why.group(1).strip("'\"")),
                ScrapedCourse.status.in_(("needs_confirmation", "excluded", "rejected")),
            ).order_by(ScrapedCourse.id))).scalars().all()
            data = [serialize(row) for row in rows]
            total = len(data)
        else:
            review = await list_review(db, ctx["university_id"], limit=200, held_only=True)
            data = [row for row in review["rows"] if row["status"] == "needs_confirmation"]
            total = review["held"]
    lines = [f"{total} matching " + ("held or excluded records." if why else "courses on hold.")]
    for row in data[:50]:
        lines.append(f"- {row['name']}: {row['status'].replace('_', ' ')} — "
                     + ", ".join(row["reasonCodes"]) + (f". Source: {row['url']}" if row["url"] else ""))
    if len(data[:50]) < total:
        lines.append(f"Showing {len(data[:50])} of {total}; the Needs confirmation view contains the full queue.")
    lines.append("Stored review and catalogue evidence only. No website was fetched and nothing was changed. "
                 "Held and excluded records cannot be approved or published.")
    await service.save_research_reply(thread_id, turn_id, run_id, {
        "role": "assistant", "turnId": turn_id, "createdAt": service.now().isoformat(),
        "content": "\n".join(lines), "actions": [], "sources": [],
        "matchedCount": total, "matchedRowIds": [r["id"] for r in data if r["id"] is not None],
    }, detail="Application eligibility holds and exclusions explained without changes.")
    return True
