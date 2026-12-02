"""Strict review-wide English verification requests, distinct from award names."""
import re


def request(prompt):
    text = prompt.strip().rstrip(".!").strip()
    # A named example can precede an explicit review-wide instruction. Do not
    # inherit its single-course scope or discard exclusions/read-only wording.
    parts = re.split(r"[.!?\n]+\s*", text)
    directive = parts[-1].strip()
    if len(parts) > 1 and not re.fullmatch(
        r"[\w ,'-]+\s+why this english scores? (?:is|are) still wrong "
        r"check (?:it|them) and fix (?:it|them)", " ".join(parts[:-1]), re.I,
    ):
        return None
    if not re.fullmatch(
        r"(?:please\s+)?(?:check|verify|review|fix|correct|update)\s+"
        r"(?:all\s+)?(?:unverified|unverify|un-verified)\s+"
        r"(?:english(?:\s+language)?|ielts)(?:\s+requirements?)?\s+scores?"
        r"(?:\s+(?:in|for)\s+this\s+review)?"
        r"(?:\s+and\s+(?:verify|fix|correct|update)\s+(?:it|them))?",
        directive, re.I,
    ):
        return None
    return dict(fields={"ielts_overall"}, names=None, scope="review",
                missing_only=False, fee_filter=None, unverified_english_only=True)
