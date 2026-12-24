"""Pure, bounded policy matching. Includes never bypass source safety checks."""
from __future__ import annotations

from contextvars import ContextVar
from copy import deepcopy
import re
from re import _parser, _constants
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator, field_validator


TbcField = Literal["fee", "english", "intake"]


class Matcher(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: Literal["title_and_url", "text", "any"] = "title_and_url"
    anyPatterns: list[str] = Field(default_factory=list, max_length=20)
    excludePatterns: list[str] = Field(default_factory=list, max_length=20)
    requireFullTime: bool = False
    requireOnCampus: bool = False
    requireInternationalFee: bool = False
    tbcField: TbcField | None = None

    @field_validator("anyPatterns", "excludePatterns")
    @classmethod
    def safe_patterns(cls, patterns):
        def inspect(nodes, unbounded=False):
            for op, arg in nodes:
                if op in {_constants.GROUPREF, _constants.GROUPREF_EXISTS,
                          _constants.ASSERT, _constants.ASSERT_NOT}:
                    raise ValueError("Backreferences and lookarounds are not supported.")
                if op in {_constants.MAX_REPEAT, _constants.MIN_REPEAT, _constants.POSSESSIVE_REPEAT}:
                    lo, hi, children = arg
                    if hi > 1000 and unbounded:
                        raise ValueError("Nested unbounded repetitions are not supported.")
                    inspect(children, unbounded or hi > 1000)
                elif op == _constants.SUBPATTERN:
                    inspect(arg[-1], unbounded)
                elif op == _constants.BRANCH:
                    if unbounded:
                        raise ValueError("Repeated alternatives are not supported.")
                    for child in arg[1]:
                        inspect(child, unbounded)
        for pattern in patterns:
            if not pattern or len(pattern) > 500:
                raise ValueError("Patterns must contain 1–500 characters.")
            try:
                inspect(_parser.parse(pattern, re.I))
            except re.error as exc:
                raise ValueError(f"Invalid pattern: {exc}") from exc
        return patterns


class PolicyRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80, pattern=r"^[a-zA-Z0-9_-]+$")
    kind: Literal["include", "exclude", "tbc"]
    title: str = Field(min_length=1, max_length=200)
    plainEnglish: str = Field(min_length=1, max_length=2000)
    enabled: bool = True
    reasonCode: str = Field(min_length=1, max_length=80, pattern=r"^[a-z0-9_]+$")
    match: Matcher

    @model_validator(mode="after")
    def meaningful(self):
        if self.kind == "tbc" and self.match.tbcField is None:
            raise ValueError("TBC rules must select a field.")
        if self.kind != "tbc" and (not self.match.anyPatterns or self.match.target == "any"):
            raise ValueError("Include/exclude rules need a title, URL or text pattern.")
        if self.kind != "tbc" and self.match.tbcField is not None:
            raise ValueError("Only TBC rules may select a TBC field.")
        return self


class PolicyEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    baseVersion: int = Field(ge=1)
    rules: list[PolicyRule] = Field(max_length=100)
    summary: str = Field(default="", max_length=500)
    previewDigest: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({rule.id for rule in self.rules}) != len(self.rules):
            raise ValueError("Rule IDs must be unique.")
        return self


def default_rules():
    def rule(id, kind, title, code, patterns=(), **match):
        return PolicyRule(id=id, kind=kind, title=title, plainEnglish=title,
                          reasonCode=code, match=Matcher(anyPatterns=list(patterns), **match)).model_dump()
    return [
        rule("include-full-time-pgce", "include", "Include full-time on-campus PGCE with international fee",
             "pgce_international_eligible", [r"\bpgce\b"], requireFullTime=True,
             requireOnCampus=True, requireInternationalFee=True,
             excludePatterns=[r"\b(?:international\s+pgce|ipgce|salaried\s+pgce)\b"]),
        rule("exclude-ipgce", "exclude", "Exclude International PGCE (iPGCE)", "online_only",
             [r"\b(?:international\s+pgce|ipgce)\b"]),
        rule("exclude-work-based-apprenticeship", "exclude",
             "Exclude apprenticeships, Assessment Only, and work-based routes", "workplace_based",
             [r"\b(?:apprenticeship|assistant\s+practitioner|assessment\s+only|school\s+direct|salaried\s+pgce|pgclthe|learning\s+and\s+teaching\s+in\s+higher\s+education)\b"]),
        rule("exclude-uk-registration-required", "exclude",
             "Exclude courses requiring existing UK professional registration",
             "requires_uk_registration_workplace",
             [r"\breturn\s+to\s+(?:nursing|midwifery|healthcare|clinical|social\s+work|practice)\b",
              r"\b(?:scphn|specialist\s+community\s+public\s+health\s+nurs\w*|post[- ]?registration|district\s+nurs\w*|health\s+visit(?:ing|or)|school\s+nurs\w*)\b"]),
        rule("exclude-short-non-visa", "exclude", "Exclude short non-visa courses (SKE, CELTA, DELTA)",
             "short_non_visa_course", [r"\b(?:subject\s+knowledge\s+enhancement|ske|celta|delta)\b"]),
        *[rule(f"tbc-missing-{suffix}", "tbc", f"Missing {field} = TBC by university",
               f"{field}_tbc", target="any", tbcField=field)
          for field, suffix in [("fee", "fee"), ("english", "english"), ("intake", "intake")]],
    ]


# None means the unchanged baseline for pure callers; live entrypoints explicitly
# load the committed database version. No process-local cache can outlive a save.
policy_context: ContextVar[tuple[int, list[dict]] | None] = ContextVar("eligibility_policy", default=None)


def policy_outcome(decision):
    """The policy-controlled part of a proof, used to detect later amendments."""
    return {"bucket": decision.get("bucket"),
            "reason_codes": list(decision.get("reason_codes") or []),
            "tbc_fields": sorted(decision.get("tbc_fields") or [])}


def evaluate_policy_rules(decision, values, *, rules=None, version=None, text=""):
    context = policy_context.get()
    if rules is None:
        version, rules = context or (1, default_rules())
    result = deepcopy(decision)
    reasons = list(result.get("reason_codes") or [])
    tbc = set(result.get("tbc_fields") or [])
    title_url = f"{values.get('course_name') or ''} {values.get('course_website') or values.get('source_url') or ''}"
    text = text[:16000]
    matches, exclusions = [], []
    tbc_enabled = set()
    for raw in rules:
        rule = PolicyRule.model_validate(raw)
        if not rule.enabled:
            continue
        m = rule.match
        haystack = (title_url if m.target == "title_and_url" else text)[:16000]
        if m.anyPatterns and not any(re.search(p, haystack, re.I) for p in m.anyPatterns):
            continue
        if any(re.search(p, haystack, re.I) for p in m.excludePatterns):
            continue
        if m.requireFullTime and not re.fullmatch(r"full[ -]*time", str(values.get("study_load") or ""), re.I):
            continue
        if m.requireOnCampus and not (
            values.get("on_campus_available") is True or
            re.fullmatch(r"on[ -]*campus|in[ -]*person", str(values.get("study_mode") or ""), re.I)
        ):
            continue
        if m.requireInternationalFee and not (values.get("international_eligible") is True and
                                               (values.get("international_fee") or 0) > 0):
            continue
        matches.append(rule.id)
        if rule.kind == "exclude":
            exclusions.append(rule.reasonCode)
        elif rule.kind == "tbc":
            tbc_enabled.add(m.tbcField)
    # These fields may be TBC only when the verified source explicitly established
    # that the value was unpublished. "Unconfirmed" is NOT proof of absence.
    # Policy only governs the fields its rules can express; other TBC fields
    # (e.g. duration, campus) keep the verifier's own decision.
    governed = set(get_args(TbcField))
    for field in sorted((tbc & governed) - tbc_enabled):
        reasons.append(f"{field}_policy_confirmation_required")
    tbc -= governed - tbc_enabled
    bucket = result["bucket"]
    if exclusions:
        bucket = "excluded"
        reasons = list(dict.fromkeys([*(reasons if bucket == result["bucket"] else []), *exclusions]))
    elif bucket == "staged" and reasons:
        bucket = "held"
    result.update(bucket=bucket, reason_codes=list(dict.fromkeys(reasons)),
                  tbc_fields=sorted(tbc) if bucket != "excluded" else [],
                  policy_version=version, matched_policy_rules=matches)
    return result
