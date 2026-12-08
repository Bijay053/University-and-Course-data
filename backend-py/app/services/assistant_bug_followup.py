"""Continue the previous staff-reported issue for a bare "solve this bug" reply.

Staff often follow a symptom report with "fix it" or "solve this bug" and no
field. The field comes only from the previous *staff* message in the same
review conversation. Assistant text, course names, URLs and values are never
carried over: the follow-up always becomes a review-wide malformed-value
repair of the earlier field(s). When the earlier message names no supported
field, the assistant asks one short question instead of guessing.
"""
from __future__ import annotations

import re

from app.services.assistant_field_anomalies import LABELS

_BARE = re.compile(
    r"(?:(?:ok(?:ay)?|yes|now|so|then|pls|please|kindly)[\s,]+)*"
    r"(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
    r"(?:solve|fix|repair|resolve|correct|sort(?:\s+out)?|handle)\s+"
    r"(?:(?:it|this|that|these|those|the|them)\s*)?"
    r"(?:(?:bugs?|issues?|problems?|errors?|one)\s*)?"
    r"(?:(?:out|too|also|now|then|please|pls|for\s+me)\s*)*"
    r"(?:as\s+well\s*)?",
    re.I,
)

# Field vocabulary for supported review-wide repairs only.
_FIELDS = {
    "course_location": r"\b(?:locations?|campus(?:es)?)\b",
    "intake_months": r"\b(?:intakes?|start\s+dates?)\b",
    "international_fee": r"\b(?:fees?|tuition)\b",
    "ielts_overall": r"\bielts\b",
    "study_mode": r"\b(?:study\s+modes?|delivery)\b",
}

QUESTION = ("Which field should I fix across this review: location, intake, "
            "international fee, IELTS overall or study mode?")


def bare_followup(prompt: str) -> bool:
    """A short fix instruction that names no field, course, URL or value."""
    text = re.sub(r"[.!?…]+", " ", (prompt or "").replace("’", "'")).strip()
    return bool(text) and len(text) <= 60 and _BARE.fullmatch(text) is not None


_NEGATION = re.compile(
    r"\b(?:do not|don't|dont|never|not|no|except|excluding|apart from|other than|without|"
    r"keep|leave|preserve|ignore|skip)\b", re.I)


def fields(text: str) -> set[str]:
    """Supported fields named positively in one staff message.

    A field mentioned anywhere in a preservation or negated clause ("keep
    fees unchanged", "don't touch IELTS", "except the fee") is protected and
    never inherited, even if the same message also names it positively.
    """
    from app.services.assistant_eligibility import split_preservation
    text = re.sub(r"https?://\S+", " ", text or "").replace("’", "'")
    positive_text, protected_text = split_preservation(text)
    positive, protected = [], [protected_text]
    for clause in re.split(r"[.;!?\n,]|\b(?:but|however|while|and then)\b", positive_text, flags=re.I):
        head, *tail = _NEGATION.split(clause, maxsplit=1)
        positive.append(head)
        protected.extend(tail)

    def named(chunk):
        return {f for f, pattern in _FIELDS.items() if re.search(pattern, chunk, re.I)}
    return named(" ".join(positive)) - named(" ".join(protected))


def resolve(prompt: str, messages) -> dict | None:
    """Return the review-wide repair prompt, a clarification, or ``None``.

    ``messages`` must be this review's own thread history, not cross-review
    context, so another review's topic can never supply the field.
    """
    if not bare_followup(prompt):
        return None
    staff = [m.get("content") or "" for m in messages or () if m.get("role") == "user"]
    if staff and staff[-1] == prompt:
        staff.pop()
    # Repeated bare replies continue the same earlier issue.
    while staff and bare_followup(staff[-1]):
        staff.pop()
    found = fields(staff[-1]) if staff else set()
    if not found:
        return {"state": "ambiguous", "question": QUESTION}
    labels = [LABELS[f] for f in sorted(found)]
    named = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
    return {
        "state": "resolved",
        "fields": found,
        # Only the field is carried over. Fixed wording keeps the existing
        # review-wide bug repair in charge of row selection.
        "prompt": f"Fix the {named} bug across this review. Do not discover or import courses.",
    }
