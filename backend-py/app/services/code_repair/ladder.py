"""Four-rung repair ladder classifier and structured escalation brief builder.

Picks the LOWEST rung that fixes the root cause:
  1. data_repair   — re-extract fields on existing pending rows
  2. config_repair — edit only the university's tracked YAML recipe (seeds,
                     A-Z URLs, URL filters, selectors, waitFor/browser, proxy,
                     fee/English hints, eligibility overrides)
  3. code_repair   — edit allowed scraper/discovery/extractor/eligibility/
                     assistant-routing Python modules
  4. escalate      — out-of-scope (frontend UI, auth, payments, DB schema/
                     migrations, infrastructure, secrets) → complete developer
                     brief with Blocked By / Details / Acceptance Criteria
"""
from __future__ import annotations

import re
from dataclasses import dataclass

RUNGS = ("data_repair", "config_repair", "code_repair", "escalate")

RUNG_LABELS = {
    "data_repair": "Rung 1 · Data repair (re-extract existing rows)",
    "config_repair": "Rung 2 · Config repair (university YAML recipe)",
    "code_repair": "Rung 3 · Code repair (scraper/assistant Python)",
    "escalate": "Rung 4 · Escalate to developer",
}

# Out-of-scope domains that MUST always escalate to Rung 4.
_ESCALATE_RULES: list[tuple[str, re.Pattern]] = [
    ("frontend_ui", re.compile(
        r"\b(?:button|css|layout|overflow|wraps?|sidebar|navbar|heading|dialog|modal|toast|"
        r"frontend|react|tailwind|tsx|react\s+component|ui\s+component|badge|ui|page\s+title|screen\s+design|"
        r"visual|color|colour|font|mobile\s+view|responsive|dropdown\s+menu)\b", re.I)),
    ("auth_security", re.compile(
        r"\b(?:login|log\s+in|otp|password|jwt|cookie|session\s+auth|permission|role\s+access|"
        r"rbac|sso|oauth|clerk|2fa|mfa)\b", re.I)),
    ("payments_billing", re.compile(
        r"\b(?:stripe|billing|payment|checkout|invoice|subscription|refund|credit\s+card)\b", re.I)),
    ("database_schema", re.compile(
        r"\b(?:alembic|migration|schema\s+change|add\s+(?:a\s+)?column|alter\s+table|"
        r"drop\s+table|create\s+index|postgres(?:ql)?\s+upgrade|database\s+index)\b", re.I)),
    ("infrastructure_secrets", re.compile(
        r"\b(?:nginx|systemd|ec2|aws|ssm|rds|terraform|docker|dns|ssl\s+cert|tls\s+cert|"
        r"secret\s+key|api\s+key|env\s+var|environment\s+variable|celery\s+worker\s+memory|"
        r"server\s+disk|deploy\s+pipeline|github\s+actions)\b", re.I)),
]

# Rung 2 (YAML config) signals: per-university discovery/transport/selector/hint issues,
# plus held *_unconfirmed fields whose values sit in page tables / key-info / JSON-LD.
_CONFIG_PATTERNS = re.compile(
    r"\b(?:a-?z\s+(?:catalogue|list|page|index|of\s+courses)|seed\s+url|catalogue\s+url|"
    r"discovery\s+collapse|missing\s+courses?\s+(?:from|on)\s+(?:the\s+)?(?:catalogue|site|a-?z)|"
    r"only\s+found\s+\d+\s+(?:of|out\s+of)|blocked\s+site|cloudflare|403|scrape\.do|proxy\s+tier|"
    r"browser\s+render|waitfor|selector|url\s+(?:include|exclude|filter|pattern)|"
    r"wayback|yaml|recipe|fee\s+page\s+hint|english\s+page\s+hint|central\s+(?:fee|english)\s+url|"
    r"default\s+currency\s+in\s+(?:yaml|config)|"
    r"(?:fee|duration|intake|campus|english)_unconfirmed|no\s+source\s+snippet|"
    r"declarative_rules|declarative\s+(?:rule|config)|config[- ]?repair|"
    r"ielts\s+bands?|ielts_(?:listening|reading|writing|speaking|bands)|"
    r"no\s+component\s+(?:part\s+)?(?:lower|less)\s+than|at\s+least\s+[\d.]+\s+in\s+each\s+component|"
    r"table_row|key_value|json[-_ ]?ld\s+.*startDate)\b",
    re.I,
)

# Rung 3 (Python code) domain matchers — system/routing/discovery/eligibility
# domains are checked before generic field keywords so an assistant-routing
# report about IELTS or location routes to assistant_routing, not the extractor.
_CODE_DOMAIN_RULES: list[tuple[str, re.Pattern]] = [
    ("bulk_fix_logging", re.compile(
        r"\b(?:bulk[- ]?fix\s+(?:progress\s+)?logs?|progress\s+logs?\s+disappear|"
        r"durable\s+log|_append_bulk_fix_log|ScrapeRuntimeLog)\b", re.I)),
    ("assistant_routing", re.compile(
        r"\b(?:scrape\s+assistant|assistant\s+(?:reply|answer|filter|count|read|prompt|error|warning|short\s+request)|"
        r"filtered\s+(?:read|query|list)|filtered_review_read|how\s+many\s+.*pending|list\s+\d+\s+pending|"
        r"still\s+all\s+ielts\s+is\s+not\s+verified|source\s+preflight|display\s+excerpt|"
        r"contains_ielts_requirements|truncated\s+at\s+24\s*k|shows?\s+warning\s+as\s+error)\b", re.I)),
    ("transport", re.compile(
        r"\b(?:rotation_failed|fail[- ]?fast|static\s+502|retry\s+loop|concurrent[- ]?request\s+exhaustion|"
        r"fetch_html_scrape_do|http_fetcher)\b", re.I)),
    ("discovery", re.compile(
        r"\b(?:archived\s+year|year[- ]?suffixed|fast\s+mode.*(?:cap|message|20\s+of)|"
        r"catalogue\s+(?:inventory|accounting|reconcil)|discovery\s+is\s+staging|"
        r"funnelback|unwrap_funnelback|listing\s+page\s+misclassified|"
        r"is_ecu_course_url|start_rank\s+pagination)\b", re.I)),
    ("whole_run", re.compile(
        r"\b(?:failed_degraded|high\s+extraction\s+errors?|\d+\s+extraction\s+errors?|"
        r"whole[- ]?run\s+fail(?:ure|ed)?|0\s+staged\s+and\s+\d+\s+(?:extraction\s+errors?|errors?)|"
        r"all\s+courses?\s+failed\s+extraction)\b", re.I)),
    ("eligibility", re.compile(
        r"\b(?:part[- ]?time[- ]?only|part_time_only|online[- ]?only|online_only|"
        r"distance[- ]?only|domestic[- ]?only|domestic_only|home[- ]?only|"
        r"not\s+open\s+to\s+international|mis[- ]?read\s+attendance|attendance\s*:\s*part[- ]?time|"
        r"eligibility|needs\s+confirmation|hold\s+state|ineligible|fee_unconfirmed|"
        r"degree\s+apprenticeship|full[- ]?time\s+on[- ]?campus|application_policy|"
        r"application_source|application[- ]review|candidate\s+evidence|confirmed\s+evidence|"
        r"catalogueBuckets|verificationComplete|offering_changed_since_verification|"
        r"zero\s+publishable|every\s+row\s+held|held\s+instead\s+of\s+excluded|"
        r"stuck\s+in\s+needs\s+confirmation|never\s+confirms\s+anything)\b", re.I)),
    ("ielts_overall", re.compile(
        r"\b(?:ielts|pte|toefl|duolingo|cambridge|english\s+(?:requirement|score|band|test)|"
        r"score[- ]before[- ]ielts|component\s+floor|each\s+element)\b", re.I)),
    ("international_fee", re.compile(
        r"\b(?:fee|tuition|per[- ]?module|15[- ]?credit|currency|aud\s+instead\s+of\s+gbp|"
        r"wrong\s+currency|fee\s+term|annual\s+fee|£\s*1,?575)\b", re.I)),
    ("course_name", re.compile(
        r"\b(?:course\s+name|title[- ]?cas(?:e|ing)|acronym|capitali[sz](?:e|ation))\b"
        r"|\b(?:pgce|mba|msc|llb|qts)\b.{0,40}\b(?:cas(?:e|ing)|capitali[sz]|acronym|lowercase|uppercase)\b", re.I)),
    ("course_location", re.compile(
        r"\b(?:location|campus)\b", re.I)),
    ("intake_months", re.compile(
        r"\b(?:intake|start\s+(?:date|month))\b", re.I)),
    ("study_mode", re.compile(
        r"\b(?:study\s+mode|delivery\s+mode|blended)\b", re.I)),
    ("duration", re.compile(
        r"\b(?:duration|length\s+of\s+course|years?\s+vs\s+months?)\b", re.I)),
]

# Rung 1 (Data repair only) signals when no bug/root-cause fix is indicated.
_DATA_ONLY = re.compile(
    r"\b(?:re-?extract\s+(?:this|these|the|all)\s+(?:(?:pending|staged|affected|selected)\s+)?(?:row|course)s?|"
    r"refresh\s+(?:from|the)\s+(?:course\s+)?page|"
    r"re-?run\s+extraction\s+on\s+pending)\b",
    re.I,
)


@dataclass(frozen=True)
class LadderDecision:
    rung: str
    field: str
    reason: str
    escalation_category: str | None = None

    def to_dict(self) -> dict:
        return {
            "rung": self.rung,
            "rungLabel": RUNG_LABELS[self.rung],
            "field": self.field,
            "reason": self.reason,
            "escalationCategory": self.escalation_category,
        }


def classify(
    report: str,
    *,
    field_hint: str | None = None,
    reproduced_in_current_code: bool | None = None,
    has_university_yaml: bool = True,
) -> LadderDecision:
    """Pick the lowest safe repair rung for a plain-English staff report."""
    text = (report or "").strip()

    # 1. Explicit out-of-scope check FIRST: never attempt code edits for UI, auth,
    #    payments, DB migrations, infra, or secrets.
    for category, pattern in _ESCALATE_RULES:
        if pattern.search(text):
            # Allow scraping-specific terms like "fee currency" or "status badge" ONLY
            # if clearly scraping-side; if the report asks to change UI/auth/schema/infra, escalate.
            if category == "frontend_ui" and re.search(
                r"\b(?:extractor|scraper|yaml|ielts|per[- ]?module|archived\s+url|a-?z\s+catalogue)\b",
                text, re.I,
            ) and not re.search(r"\b(?:ui|frontend|react|component|tsx|button|css|wraps?|heading)\b", text, re.I):
                continue
            return LadderDecision(
                rung="escalate",
                field=field_hint or category,
                reason=f"Outside scraper/assistant backend scope ({category.replace('_', ' ')}). "
                       "Generating a developer brief instead of modifying code.",
                escalation_category=category,
            )

    # 2. If the bug did NOT reproduce in current code, Rung 1 (data repair) suffices.
    if reproduced_in_current_code is False:
        return LadderDecision(
            rung="data_repair",
            field=field_hint or "course_location",
            reason="Current extractor already produces clean values on the stored pages; "
                   "re-extracting pending rows is sufficient (no config or code change needed).",
        )

    if _DATA_ONLY.search(text) and not re.search(
        r"\b(?:bug|wrong|broken|fix\s+the\s+scraper|code|yaml|regex|extractor|parser)\b", text, re.I
    ):
        return LadderDecision(
            rung="data_repair",
            field=field_hint or _detect_field(text),
            reason="Staff requested a field refresh on existing rows without a scraper defect.",
        )

    # 3. Check Rung 2 (per-university YAML config repair) before Rung 3 (Python code).
    if has_university_yaml and _CONFIG_PATTERNS.search(text) and not re.search(
        r"\b(?:archived\s+year[- ]?slug|fast\s+mode.*message|regex|smart_case|acronym|"
        r"ai_fallback|assistant|bulk[- ]?fix|eligibility\s+hold|part[- ]?time\s+per[- ]?module|"
        r"http_fetcher|fetch_html_scrape_do|rotation_failed)\b",
        text, re.I,
    ):
        return LadderDecision(
            rung="config_repair",
            field="config_yaml",
            reason="University-specific discovery, selector, transport, or hint configuration "
                   "can be fixed in the university's YAML recipe without changing shared Python code.",
        )

    # 4. Rung 3 (shared Python code repair within the strict allowlist).
    field = field_hint or _detect_field(text)
    if field:
        return LadderDecision(
            rung="code_repair",
            field=field,
            reason=f"Root cause is in shared backend scraping/assistant logic ({field}); "
                   "requires a sandbox-validated Python fix and cross-university replay gate.",
        )

    # 5. Unknown/unmapped scope → fail closed to Rung 4 (escalate).
    return LadderDecision(
        rung="escalate",
        field="unknown",
        reason="Could not safely map this report to an allowed scraper or assistant repair scope.",
        escalation_category="unmapped_scope",
    )


def _detect_field(text: str) -> str:
    for field, pattern in _CODE_DOMAIN_RULES:
        if pattern.search(text):
            return field
    return ""


def build_developer_brief(
    *,
    report: str,
    decision: LadderDecision,
    university_name: str = "",
    job_id: str = "",
    evidence: list[dict] | None = None,
) -> dict:
    """Build a complete Rung 4 developer brief (Blocked By / Details / Acceptance Criteria)."""
    category = (decision.escalation_category or "out_of_scope").replace("_", " ")
    evidence_lines = []
    for item in (evidence or [])[:6]:
        name = item.get("name") or item.get("url") or f"Row {item.get('id', '?')}"
        detail = item.get("reason") or item.get("value") or ""
        evidence_lines.append(f"- {name}: {detail}".strip())

    blocked_by = (
        f"Scrape Assistant guardrail ({category}): automatic repairs are restricted to "
        "per-university YAML recipes and allowlisted scraper/discovery/extractor/eligibility/"
        "assistant-routing Python modules. Changes to frontend UI, authentication, payments, "
        "database schema/migrations, infrastructure, or secrets require developer review."
    )
    details = (
        f"Staff report: {report.strip()}\n"
        + (f"University: {university_name}\n" if university_name else "")
        + (f"Scrape job: {job_id}\n" if job_id else "")
        + f"Classification: {decision.reason}"
        + ("\nEvidence:\n" + "\n".join(evidence_lines) if evidence_lines else "")
    )
    acceptance_criteria = [
        f"Root cause described in the staff report ({report.strip()[:140]}) is resolved without regressing existing tests.",
        "Full-time, on-campus, international eligibility and hold rules remain enforced; no courses are auto-approved or auto-published.",
        "Automated regression test covers the reported symptom and passes cleanly.",
    ]
    if evidence_lines:
        acceptance_criteria.append(
            f"Verified against the {len(evidence_lines)} cited evidence item(s) before release."
        )
    markdown = (
        "### Developer Brief\n\n"
        f"**Blocked By**\n{blocked_by}\n\n"
        f"**Details**\n{details}\n\n"
        "**Acceptance Criteria**\n"
        + "\n".join(f"- {c}" for c in acceptance_criteria)
    )
    return {
        "blockedBy": blocked_by,
        "details": details,
        "acceptanceCriteria": acceptance_criteria,
        "category": decision.escalation_category or "out_of_scope",
        "markdown": markdown,
    }
