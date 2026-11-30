"""Resolve short delivery/campus corrections without fuzzy or global selection."""
import re
import unicodedata
from functools import lru_cache
from urllib.parse import urldefrag

FIELD = r"(?:course\s+)?(?:locations?|campus(?:es)?|study\s+mode|delivery(?:\s+mode)?)"
REQUEST = re.compile(
    rf"^\s*(?:please\s+)?(?:fix|correct|repair|update)\s+(?:the\s+)?"
    rf"{FIELD}(?:\s*(?:and|&|,)\s*{FIELD})*\s+for\s+(.+?)\s*[.!]?\s*$",
    re.I,
)
AWARDS = set("ba ma bsc msc beng meng mba llb llm phd fdsc pgcert pgdip".split())
FILLER = {"and", "of", "in", "the", "course", "degree", "hons", "honours"}


def tokens(value):
    return re.findall(r"\w+", unicodedata.normalize("NFKC", value).casefold())


def resolve(prompt, samples):
    """None preserves legacy commands; unresolved named subsets never run."""
    from app.services.assistant_course_names import family_identity

    match = REQUEST.fullmatch(prompt)
    if not match:
        return None
    names = match[1].strip().rstrip(".!")
    if (len(names) > 350 or re.search(r"https?://|[.!?\n]|\b(?:row|record)\s*#?\d", names, re.I)
            or re.search(r"\b(?:all|every|each|these|those|this|current|pending|missing|review)\b", names, re.I)):
        return None
    parts = re.split(r"\s+and\s+|\s*&\s*|\s*[,;]\s*", names, flags=re.I)
    if not parts or len(parts) > 9:
        return None
    inventory = []
    for row in samples:
        words = tokens(row["name"])
        subject = [w for w in words if w not in FILLER | AWARDS]
        key = family_identity({"title": row["name"], "url": urldefrag(row.get("url") or "")[0]})
        inventory.append((row, subject, set(words) & AWARDS, key))

    @lru_cache(None)
    def candidates(start, end):
        words = tokens(" and ".join(parts[start:end]))
        subject = [w for w in words if w not in FILLER | AWARDS]
        awards = set(words) & AWARDS
        if not subject or sum(map(len, subject)) < 5:
            return ()
        found = []
        for row, title, qualifications, key in inventory:
            if not awards <= qualifications:
                continue
            remaining = iter(title)
            if all(any(word == item for item in remaining) for word in subject):
                found.append((subject == title, key))
        exact = any(item[0] for item in found)
        return tuple(sorted({key for is_exact, key in found if is_exact == exact}))

    @lru_cache(None)
    def partitions(start):
        if start == len(parts):
            return ((),)
        found = []
        for end in range(start + 1, len(parts) + 1):
            choices = candidates(start, end)
            if choices:
                for rest in partitions(end):
                    found.append((choices,) + rest)
        if not found:
            return ()
        # An internal "and" in one known title must not create two awards.
        shortest = min(map(len, found))
        return tuple(path for path in found if len(path) == shortest)

    paths = partitions(0)
    if not paths:
        return {"state": "unresolved", "rows": []}
    selected = set()
    ambiguous = len(paths) != 1
    for path in paths:
        for choices in path:
            ambiguous |= len(choices) != 1
            selected.update(choices)
    rows = [row for row, _, _, key in inventory if key in selected]
    return {"state": "choice" if ambiguous else "resolved", "rows": rows}


def clarification(resolution):
    if resolution["state"] == "unresolved":
        return ("I could not match every named course in this review. Please use the full course names "
                "in your fix request. No courses were changed or discovered.")
    titles = list(dict.fromkeys(row["name"] + " — " + row.get("url", "") for row in resolution["rows"]))
    return ("More than one course matches those names: " + "; ".join(titles[:10])
            + ". Please specify the full award title or official course URL in your fix request. "
            "No courses were changed.")
