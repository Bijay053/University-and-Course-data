"""Strict review-wide English verification requests, distinct from award names."""
import re

_ALTERNATIVES = frozenset(
    test + "_" + skill for test in ("pte", "toefl")
    for skill in ("overall", "listening", "reading", "writing", "speaking", "accepted")
)
_UNVERIFIED = r"(?:unverified|unveriified|unverify|un-verified|unversified|universified|univerified|unverfied|unverifed|not\s+verified)"
_ALT_TEST = r"(?:pte|toefl|tofel)"


def _informal(text):
    """Recognize one informal review-wide request about unverified scores.

    Example: "there is still error in ielts verify all unverified score also
    there is error in PTE and Tofel which does not match equivalent".
    It must ask to verify/fix *unverified* scores and contain no selector,
    exclusion, URL or read-only wording that would make a review-wide write
    unsafe.
    """
    if re.search(
        r"https?://|\b(?:row|record)\s*#?\s*\d|\b(?:except|excluding|exclude|only|"
        r"preview|read[- ]only|do not|don't|dont|never|without|remove|delete|"
        r"approve|publish|add|discover)\b|#\d",
        text, re.I,
    ):
        return None
    if not re.search(
        rf"\b(?:verify|check|fix|correct|update|review)\s+(?:all\s+)?(?:the\s+)?"
        rf"{_UNVERIFIED}\s+(?:(?:english(?:\s+language)?|ielts)\s+)?"
        rf"(?:requirements?\s+)?scores?\b"
        rf"|\b(?:verify|check|fix|correct|update|review)\s+(?:all\s+)?(?:the\s+)?"
        rf"{_UNVERIFIED}\s+(?:english(?:\s+language)?|ielts)\b",
        text, re.I,
    ):
        return None
    # Every remaining clause must be about English score errors; any other
    # words could be an unrecognized course or field selector.
    allowed = {
        "there", "is", "are", "still", "an", "a", "error", "errors", "issue", "issues",
        "problem", "problems", "mistake", "mistakes", "in", "with", "also", "aldo", "and",
        "please", "the", "all", "score", "scores", "requirement", "requirements", "english",
        "language", "ielts", "pte", "toefl", "tofel", "which", "that", "does", "do", "not",
        "match", "matches", "equivalent", "equivalence", "equivalency", "enquivalent",
        "equivelent", "wrong", "incorrect", "verify", "check", "fix", "correct", "update",
        "review", "it", "them", "unverified", "unverify", "un", "verified", "to", "for", "this",
    }
    rest = [w for w in re.findall(r"[^\W_]+", text.casefold()) if w not in allowed]
    if rest:
        return None
    fields = {"ielts_overall"}
    if re.search(rf"\b{_ALT_TEST}\b", text, re.I):
        fields |= _ALTERNATIVES
    return dict(fields=fields, names=None, scope="review",
                missing_only=False, fee_filter=None, unverified_english_only=True)


_UNSAFE = (r"https?://|\b(?:row|record)\s*#?\s*\d|#\d|\b(?:except|excluding|exclude|only|"
           r"preview|read[- ]only|do not|don't|dont|never|without|remove|delete|"
           r"approve|publish|add|discover)\b")


def _example_and_others(text):
    """"<course> is not verified. There are other courses as well, IELTS
    unverified, fix it" names one example and asks for every unverified
    course. Scope to the unverified cohort; never the whole review."""
    if re.search(_UNSAFE, text, re.I):
        return None
    parts = [p.strip() for p in re.split(r"[.!?\n]+\s*", text) if p.strip()]
    if len(parts) < 2:
        return None
    if not re.fullmatch(rf"[\w ,'()&-]+?\s+(?:is|are)\s+(?:still\s+)?{_UNVERIFIED}",
                        parts[0], re.I):
        return None
    rest = " ".join(parts[1:])
    if not re.fullmatch(
        rf"(?:and\s+)?(?:there\s+are|also)?\s*(?:other|more)\s+courses?\s+(?:as\s+well|too|also)?\s*"
        rf"(?:(?:with|have|has)\s+)?(?:(?:english|ielts)\s+)?(?:scores?\s+)?(?:are\s+|is\s+)?"
        rf"(?:{_UNVERIFIED})?\s*(?:(?:english|ielts)\s+)?(?:scores?\s+)?(?:{_UNVERIFIED})?\s*,?\s*"
        rf"(?:please\s+)?(?:fix|verify|check|correct)\s+(?:it|them|all|those|these)(?:\s+please)?",
        rest, re.I,
    ) or not re.search(_UNVERIFIED, rest, re.I) or not re.search(r"\b(?:ielts|english)\b", rest, re.I):
        return None
    return dict(fields={"ielts_overall"}, names=None, scope="review",
                missing_only=False, fee_filter=None, unverified_english_only=True)


def _which_unverified(text):
    """"verify ielts which is only unverified in pending courses": the
    "only" limits the request to the unverified cohort; it never widens it."""
    if re.search(r"https?://|\b(?:row|record)\s*#?\s*\d|#\d|\b(?:except|excluding|exclude|"
                 r"preview|read[- ]only|do not|don't|dont|never|without|remove|delete|"
                 r"approve|publish|add|discover)\b", text, re.I):
        return None
    if not re.fullmatch(
        rf"(?:please\s+)?(?:verify|check|fix|correct|review)\s+(?:all\s+)?(?:the\s+)?"
        rf"(?:english(?:\s+language)?\s+|ielts\s+)(?:requirements?\s+)?(?:scores?\s+)?"
        rf"(?:which|that|where)\s+(?:is|are)\s+(?:only\s+|still\s+)?{_UNVERIFIED}"
        rf"(?:\s+(?:in|from|for|on)\s+(?:the\s+|this\s+)?"
        rf"(?:pending(?:\s+(?:courses?|list|review|courses?\s+list))?|review|list))?",
        text, re.I,
    ):
        return None
    return dict(fields={"ielts_overall"}, names=None, scope="review",
                missing_only=False, fee_filter=None, unverified_english_only=True)


def request(prompt):
    text = prompt.strip().rstrip(".!").strip()
    # A status complaint followed by an explicit repair directive is not a
    # malformed-number report. Match the whole instruction so qualifiers,
    # sources, named courses and read-only wording cannot be discarded.
    if re.fullmatch(
        rf"(?:please\s+)?(?:still\s+)?(?:all\s+)?"
        rf"(?:ielts|english(?:\s+language)?(?:\s+requirements?)?)"
        rf"(?:\s+scores?)?\s+(?:is|are)\s+(?:still\s+)?{_UNVERIFIED}"
        rf"\s*[,;.!]?\s+(?:please\s+)?(?:fix|verify|check|correct|update)\s+"
        rf"(?:the\s+)?{_UNVERIFIED}\s+(?:ones?|courses?|scores?|requirements?)",
        text, re.I,
    ):
        return dict(fields={"ielts_overall"}, names=None, scope="review",
                    missing_only=False, fee_filter=None, unverified_english_only=True)
    informal = _informal(text) or _example_and_others(text) or _which_unverified(text)
    if informal:
        return informal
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
        r"(?:english(?:\s+language)?|ielts)(?:\s+requirements?)?(?:\s+scores?)?"
        r"(?:\s+(?:in|for)\s+(?:this|the)\s+(?:review|pending\s+courses?))?"
        r"(?:\s+and\s+(?:verify|fix|correct|update)\s+(?:it|them))?",
        directive, re.I,
    ):
        return None
    return dict(fields={"ielts_overall"}, names=None, scope="review",
                missing_only=False, fee_filter=None, unverified_english_only=True)
