"""Observed page coverage, independent of the model's prose or conclusions."""
from urllib.parse import urlsplit

from app.services.source_timeout import is_timed_out_source


def _state(source):
    if source is None or is_timed_out_source(source):
        # A time-budget stop leaves the page unchecked; it is not a failure.
        return "unchecked"
    return "checked" if source.get("verified") else "failed"


def research_coverage(rows, sources):
    def key(value):
        return urlsplit(str(value or ""))._replace(fragment="").geturl().rstrip("/")

    checked = {key(source["url"]): source for source in sources if source.get("url")}
    counts = {"total": len(rows), "checked": 0, "failed": 0, "unchecked": 0, "timedOut": 0}
    items = []
    for row in rows:
        source = checked.get(key(row.get("url")))
        state = _state(source)
        counts[state] += 1
        if is_timed_out_source(source):
            counts["timedOut"] += 1
        items.append({"id": row["id"], "name": row["name"], "url": row.get("url"), "pageStatus": state,
                      **({"timedOut": True} if is_timed_out_source(source) else {})})
    course_summary = (
        f"Course-page coverage: {counts['checked']}/{counts['total']} read successfully, "
        f"{counts['failed']} unavailable, {counts['unchecked']} not checked"
        + (f" ({counts['timedOut']} reached the source-check time limit; their saved values were "
           "left unchanged and they are not failed repairs)" if counts["timedOut"] else "")
        + "."
    )
    # A central PDF is evidence for applicability research, not a course page.
    # Report its attempted read even when the requested URL matches no row.
    source_items = []
    for source in checked.values():
        source_items.append({
            "url": source["url"],
            "sourceType": source.get("sourceType") or (
                "pdf" if urlsplit(source["url"]).path.lower().endswith(".pdf") else "html"
            ),
            "pageStatus": _state(source),
            **({"timedOut": True} if is_timed_out_source(source) else {}),
            **({"error": source["error"]} if source.get("error") else {}),
        })

    def totals(entries):
        return {"total": len(entries),
                "checked": sum(item["pageStatus"] == "checked" for item in entries),
                "failed": sum(item["pageStatus"] == "failed" for item in entries),
                "unchecked": sum(item["pageStatus"] == "unchecked" for item in entries)}

    source_counts = totals(source_items)
    pdf_counts = totals([item for item in source_items if item["sourceType"] == "pdf"])
    summaries = [course_summary] if rows else []
    if source_items:
        summaries.append(
            f"Source checks: {source_counts['checked']}/{source_counts['total']} read successfully, "
            f"{source_counts['failed']} unavailable"
            + (f", {source_counts['unchecked']} not checked within the time limit"
               if source_counts["unchecked"] else "")
            + "."
        )
    if pdf_counts["total"]:
        summaries.append(
            f"PDF checks: {pdf_counts['checked']}/{pdf_counts['total']} read successfully, "
            f"{pdf_counts['failed']} unavailable"
            + (f", {pdf_counts['unchecked']} not checked within the time limit"
               if pdf_counts["unchecked"] else "")
            + ". "
            "Reading central guidance does not establish its applicability to every course."
        )
    return {
        **counts, "rows": items,
        "sourceChecks": {**source_counts, "rows": source_items, "pdf": pdf_counts},
        "summary": " ".join(summaries) or "No source checks were requested.",
    }
