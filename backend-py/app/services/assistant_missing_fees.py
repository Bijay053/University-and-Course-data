"""Recognize missing-fee requests without turning them into populated rechecks."""
import math
import re


def requested(prompt):
    # Negated/read-only directives are handled by the field router first.
    text = re.sub(r"https?://\S+", " ", prompt)
    text = " ".join(
        re.split(r"\b(?:do not|don't|dont|never)\b", clause, maxsplit=1, flags=re.I)[0]
        for clause in re.split(r"[.;!?\n]|\b(?:but|then|however)\b", text, flags=re.I)
    )
    if re.search(
        r"\b(?:incorrect|wrong|outdated|stale|inaccurate)\s+"
        r"(?:(?:international|tuition|course)\s+)*fees?\b", text, re.I
    ):
        return False
    return bool(re.search(
        r"\b(?:missing|blank|empty|absent|unfilled)\s+"
        r"(?:(?:international|tuition|course)\s+)*fees?\b"
        r"|\bfees?\s+(?:(?:is|are|that|which)\s+)*(?:missing|blank|empty|absent)\b"
        r"|\bwithout\s+(?:(?:an?|international|tuition|course)\s+)*fees?\b",
        text, re.I))


def missing(row):
    """Absent sample keys are unknown; zero/negative stored prices are missing."""
    if "fee" not in row:
        return False
    value = row["fee"]
    if value is None or value == "":
        return True
    if isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value)) and float(value) <= 0
    except (TypeError, ValueError, OverflowError):
        return False
