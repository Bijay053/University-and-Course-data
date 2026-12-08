"""Source-check timeouts are unchecked sources, not failed repairs.

A page that could not be read within its time budget proves nothing about the
course: saved values stay unchanged and the source remains unchecked. Progress
totals and assistant replies must keep these apart from repairs whose saved
values could not be corrected.
"""

SOURCE_TIMEOUT_MESSAGE = "Source check reached its time budget; this source remains unchecked."
COURSE_TIMEOUT_MESSAGE = (
    "Official page check reached its time budget; this course was not checked "
    "and its saved values were left unchanged."
)
SOURCE_TIMEOUT_REASON_CODES = frozenset({"source_timeout", "budget_exhausted"})


def timed_out_source(url, source_type="html", message=SOURCE_TIMEOUT_MESSAGE):
    return {"url": url, "verified": False, "sourceType": source_type,
            "timedOut": True, "error": message}


def is_timed_out_source(source) -> bool:
    return bool(source) and not source.get("verified") and source.get("timedOut") is True


def is_source_unchecked(result) -> bool:
    """A Fix result whose only problem is that its source was not read in time."""
    if not result or result.get("ok") is not False:
        return False
    return (result.get("source_unchecked") is True
            or result.get("reason_code") in SOURCE_TIMEOUT_REASON_CODES
            or result.get("recovery_reason_code") == "source_timeout")


def is_timeout_exception(exc) -> bool:
    """Built-in, HTTPX, or converted (``timed_out``) time-budget stops."""
    import httpx
    return (isinstance(exc, (TimeoutError, httpx.TimeoutException))
            or getattr(exc, "timed_out", False) is True)
