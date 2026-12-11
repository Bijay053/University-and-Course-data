"""Ask the model for a bounded scraper/YAML repair plus a failing regression test.

The model only proposes text edits and a standalone pytest regression test. It
never runs code, sees credentials, touches existing tests, or modifies the live
tree; every proposal is applied and judged in a namespace-jailed sandbox.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from app.services.assistant_field_anomalies import LABELS

SYSTEM = """You fix bugs in a Python university-course web scraper and Scrape Assistant backend.
You receive:
- The plain-English staff bug report and chosen repair rung (config_repair or code_repair)
- Failing course pages / evidence excerpts (when available)
- The full text of the ONLY files you may change

Return JSON:
{
  "diagnosis": str,
  "explanation": str,
  "risk": "low" | "medium" | "high",
  "risk_reason": str,
  "regression_test": str,
  "edits": [{"path": str, "find": str, "replace": str}]
}

Rules:
- Each "find" must be copied verbatim from the given file and occur exactly once.
- Make the smallest general fix. Never hard-code a specific course, URL, or university hostname
  in shared Python code — per-university quirks belong ONLY in the university's YAML recipe.
- Never edit any existing test file. Instead, put a standalone pytest test in "regression_test"
  (imports + one or more def test_... functions) that FAILS before your edits and PASSES after.
- Do not add imports other than standard-library text/typing helpers (re, unicodedata, html,
  datetime, collections, typing); never use eval/exec/open/os/sys/subprocess/network.
- Respect the mandatory eligibility rule: only full-time, on-campus, international options may
  be staged; unclear/ambiguous/conflicting facts go to the hold state; never auto-publish.
- NEVER weaken application_policy.py when courses are held because evidence lacks a source snippet
  or has conflicting multi-year dates. Fix extraction via per-university YAML rules instead!
- When editing a university YAML recipe (config_repair), you can use generic declarative primitives
  under `extraction.declarative_rules`:
    - table_row:       {field, type: table_row, row_label_regex, column_header_regex?, value_regex?, scope_selector?, prefer_span?, reject_span?, override: true}
    - heading_sibling: {field, type: heading_sibling, label_regex, value_regex?, scope_selector?, prefer_span?, reject_span?, normalize_campus?, override: true}
    - key_value:       {field, type: key_value, label_regex, value_regex?, scope_selector?, prefer_span?, reject_span?, normalize_campus?, override: true}
    - json_ld:         {field, type: json_ld, path, filter: date>=today | current_academic_year, value_regex?, normalize_campus?, override: true}
    - accordion_tab / embedded_json / interaction_select also supported.
  Allowed `field` values: international_fee, duration, intake_months, ielts_overall, ielts_bands, ielts_listening, ielts_reading, ielts_writing, ielts_speaking, course_location, study_mode, study_load, course_name.
  For IELTS component floors, use `field: ielts_bands` (populates ielts_listening/reading/writing/speaking from phrases like "no component part lower than X" or "at least X in each component", leaving bands empty on overall-only pages).
  For `field: course_location`, set `normalize_campus: true` to strip university/brand prefixes from parenthesised campus labels (e.g. "Example University (Main Campus)" -> "Main Campus").
  Every declarative rule automatically emits verbatim snippet + selector evidence for gate confirmation.
- For config_repair generated_test, test behavior by loading the EXACT replay fixture, URL, and
  patched university config using `load_replay_fixture()` (same loader, same patched config, same URL as replay):
    from app.services.code_repair.harness import load_replay_fixture
    from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules
    sample_html, url, cfg = load_replay_fixture()
    payload, evidence = {}, []
    apply_declarative_rules(sample_html, url, payload, evidence, cfg.extraction.declarative_rules)
  Do NOT invent a minimal synthetic HTML table missing the real <thead> Full-time / Part-time headers,
  and do NOT hardcode a fake URL that differs from the fixture page's URL!
  NEVER assert brittle raw-string regex substrings against the YAML file text.
  USE THESE EXACT IMPORTS AND SIGNATURES ONLY (do NOT invent app.services.scraper_config; NEVER call load_uni_config() with no args):
    from app.services.code_repair.harness import load_replay_fixture
    from app.services.scraper.config.loader import load_uni_config, load_uni_config_for
    from app.services.scraper.config.schema import DeclarativeFieldRule, ExtractionConfig
    from app.services.scraper.extractors.declarative_yaml import apply_declarative_rules
    # Note: evidence MUST be a list (`evidence = []`, NOT `{}`), and payload["international_fee"] is a float (e.g. 17600.0).
- If you cannot produce a safe fix, return "edits": [] and explain why.
"""


class RepairBudgetExceeded(RuntimeError):
    pass


def _excerpt(html: str, value) -> str:
    text = " ".join(map(str, value)) if isinstance(value, list) else str(value or "")
    tokens = sorted({t for t in re.findall(r"[A-Za-z£$€0-9]{4,}", text)}, key=len, reverse=True)
    index = -1
    for token in tokens:
        index = html.find(token)
        if index >= 0:
            break
    if index < 0:
        index = len(html) // 2
    snippet = html[max(0, index - 2500): index + 1500]
    snippet = re.sub(r"<(script|style)\b.*?</\1>", "", snippet, flags=re.S | re.I)
    return re.sub(r"\s+", " ", snippet)[:3500]


def _select_file_windows(text: str, report: str, field: str, max_chars: int = 44_000) -> str:
    """For large Python files, include imports plus windows around symbols matching the report."""
    if len(text) <= max_chars:
        return text
    lines = text.splitlines(keepends=True)
    keywords = {
        w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", f"{report} {field}")
        if w.lower() not in {
            "that", "this", "with", "from", "when", "only", "into", "their", "have",
            "should", "never", "must", "course", "courses", "university", "scrape",
            "assistant", "repair", "code", "fix", "wrong", "still", "page", "pages",
        }
    }
    scored: list[tuple[int, int]] = []
    for idx, line in enumerate(lines):
        low = line.lower()
        hits = sum(1 for kw in keywords if kw in low)
        if hits:
            bonus = 2 if re.match(r"^\s*(?:async\s+)?def\s+|^\s*_[A-Z_]+\s*=", line) else 0
            scored.append((hits + bonus, idx))
    scored.sort(key=lambda x: (-x[0], x[1]))

    ranges: list[tuple[int, int]] = [(0, min(80, len(lines)))]
    budget = sum(len(lines[i]) for i in range(ranges[0][0], ranges[0][1]))
    for _score, center in scored:
        start = max(0, center - 35)
        end = min(len(lines), center + 65)
        if any(not (end < r0 or start > r1) for r0, r1 in ranges):
            continue
        chunk_len = sum(len(lines[i]) for i in range(start, end))
        if budget + chunk_len > max_chars:
            continue
        ranges.append((start, end))
        budget += chunk_len
        if budget >= max_chars - 2000:
            break
    ranges.sort()
    merged: list[tuple[int, int]] = []
    for s, e in ranges:
        if merged and s <= merged[-1][1] + 5:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    out = []
    prev_end = 0
    for s, e in merged:
        if s > prev_end:
            out.append(f"\n# ... [lines {prev_end + 1}-{s} omitted] ...\n")
        out.append("".join(lines[s:e]))
        prev_end = e
    if prev_end < len(lines):
        out.append(f"\n# ... [lines {prev_end + 1}-{len(lines)} omitted] ...\n")
    return "".join(out)


def build_prompt(
    field: str,
    examples: list[dict],
    files: dict[str, str],
    feedback: str | None,
    *,
    report: str = "",
    rung: str = "code_repair",
    reference_context: str = "",
    git_history: str = "",
    db_evidence: dict | None = None,
    server_tracebacks: str = "",
    previous_edits: list[dict] | None = None,
    evidence_diff: dict | None = None,
) -> str:
    parts = [
        f"Repair rung: {rung}",
        f"Target domain/field: {field} ({LABELS.get(field, field)})",
    ]
    if report:
        parts.append(f"Staff report: {report}")
    parts.append("")
    if evidence_diff and (evidence_diff.get("fields") or evidence_diff.get("suggestedYamlRules")):
        parts.append("Evidence-diff diagnosis (live/retained DOM inspection — use these exact structures/rules):")
        parts.append(json.dumps(evidence_diff, default=str)[:5000])
        parts.append("")
    if db_evidence:
        parts.append("Job / DB / log evidence (read-only):")
        parts.append(json.dumps(db_evidence, default=str)[:4000])
        parts.append("")
    if server_tracebacks:
        parts.append("Server API tracebacks (read-only):")
        parts.append(server_tracebacks[:4000])
        parts.append("")
    if git_history:
        parts.append("Recent git history for relevant files (read-only):")
        parts.append(git_history[:2500])
        parts.append("")
    if examples:
        parts.append("Failing pages / evidence:")
        for item in examples[:6]:
            parts.append(json.dumps({
                "url": item.get("url"),
                "storedValue": item.get("stored"),
                "currentExtractorValue": item.get("baseline"),
                "problem": item.get("reason"),
            }, default=str))
            if item.get("html"):
                parts.append("HTML excerpt: " + _excerpt(item["html"], item.get("baseline") or item.get("stored")))
            parts.append("")
    if reference_context:
        parts.append("Read-only referenced symbols from the repository (do NOT edit these files; use them to match exact constructors/types):")
        parts.append(reference_context)
        parts.append("")
    for path, text in files.items():
        parts.append(f"===== FILE {path} =====")
        parts.append(_select_file_windows(text, report, field))
    if previous_edits:
        parts.append("")
        parts.append("Last checkpointed edits (resuming from previous attempt — iterate from these instead of starting over):")
        parts.append(json.dumps(previous_edits, default=str)[:5000])
    if feedback:
        parts.append("")
        parts.append("Your previous attempt was rejected by the sandbox (fix these exact errors):\n" + feedback[:8000])
    return "\n".join(parts)


async def draft(
    thread_id: str,
    field: str,
    examples: list[dict],
    root: Path,
    allowed: list[str],
    feedback: str | None = None,
    *,
    report: str = "",
    rung: str = "code_repair",
    cost_state: dict | None = None,
    git_history: str = "",
    db_evidence: dict | None = None,
    server_tracebacks: str = "",
    token_cap: int | None = None,
    usd_cap: float | None = None,
    previous_edits: list[dict] | None = None,
    evidence_diff: dict | None = None,
) -> dict:
    """Return {"diagnosis", "explanation", "risk", "risk_reason", "regression_test", "edits", "usage"}."""
    from app.config import settings
    from app.database import AsyncSessionLocal
    from app.services.ai.openai_client import _MODEL, _client
    from app.services.scrape_agent_v2.spend import estimate, rates, reserve, settle

    cost = cost_state if cost_state is not None else {"tokens": 0, "usd": 0.0}
    default_tokens = int(getattr(settings, "assistant_code_repair_max_llm_tokens", 600_000))
    hard_tokens = int(getattr(settings, "assistant_code_repair_hard_token_ceiling", 1_500_000))
    default_usd = float(getattr(settings, "assistant_code_repair_max_usd", 5.00))
    hard_usd = float(getattr(settings, "assistant_code_repair_hard_usd_ceiling", 15.00))
    max_tokens = min(int(token_cap) if token_cap else default_tokens, hard_tokens)
    max_usd = min(float(usd_cap) if usd_cap else default_usd, hard_usd)
    cost["tokenCap"] = max_tokens
    cost["hardTokenCeiling"] = hard_tokens
    cost["usdCap"] = max_usd
    cost["hardUsdCeiling"] = hard_usd
    if cost["tokens"] >= max_tokens:
        raise RepairBudgetExceeded(
            f"Repair stopped: per-repair LLM token cap reached ({cost['tokens']:,} / {max_tokens:,} tokens; "
            f"hard ceiling {hard_tokens:,})."
        )
    if cost["usd"] >= max_usd:
        raise RepairBudgetExceeded(
            f"Repair stopped: per-repair cost cap reached (${cost['usd']:.4f} / ${max_usd:.2f}; "
            f"hard ceiling ${hard_usd:.2f})."
        )

    from app.services.code_repair.agent_tools import read_git_history, resolve_symbol_context
    files = {path: (root / path).read_text(encoding="utf-8") for path in allowed if (root / path).exists()}
    ref_ctx = resolve_symbol_context(root, report, allowed)
    hist = git_history or read_git_history(root, allowed, limit=8)
    user = build_prompt(
        field, examples, files, feedback,
        report=report, rung=rung, reference_context=ref_ctx,
        git_history=hist, db_evidence=db_evidence,
        server_tracebacks=server_tracebacks,
        previous_edits=previous_edits,
        evidence_diff=evidence_diff,
    )
    client = _client()
    if client is None:
        raise RuntimeError("The AI connection is not configured, so no repair could be drafted.")

    # Use spend reservation when DB is reachable; in standalone evals without DB, still enforce local caps.
    receipt = prices = None
    try:
        receipt, prices = await reserve(AsyncSessionLocal, settings, thread_id, _MODEL,
                                        {"system": SYSTEM, "user": user})
    except Exception:
        if thread_id != "eval-harness":
            raise

    response = await client.with_options(max_retries=0).responses.create(
        model=_MODEL,
        input=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
        text={"format": {"type": "json_object"}},
        reasoning={"effort": "medium"},
        max_output_tokens=12000,
        store=False,
        service_tier="default",
        timeout=240,
    )
    if receipt is not None:
        await settle(AsyncSessionLocal, receipt, prices, response.usage)

    in_tok = int(getattr(response.usage, "input_tokens", 0) or 0)
    out_tok = int(getattr(response.usage, "output_tokens", 0) or 0)
    call_tokens = in_tok + out_tok
    _, price_in, price_out = rates(settings)
    call_usd = float(estimate(in_tok, out_tok, price_in, price_out))
    cost["tokens"] = int(cost.get("tokens", 0)) + call_tokens
    cost["usd"] = round(float(cost.get("usd", 0.0)) + call_usd, 6)

    if response.status != "completed":
        raise RuntimeError("The model did not finish drafting a repair.")
    try:
        data = json.loads(response.output_text or "")
    except json.JSONDecodeError as exc:
        raise RuntimeError("The drafted repair was not valid JSON.") from exc
    edits = data.get("edits") if isinstance(data.get("edits"), list) else []
    risk = str(data.get("risk") or "medium").lower()
    if risk not in ("low", "medium", "high"):
        risk = "medium"
    return {
        "diagnosis": str(data.get("diagnosis") or "")[:2000],
        "explanation": str(data.get("explanation") or "")[:2000],
        "risk": risk,
        "risk_reason": str(data.get("risk_reason") or "")[:500],
        "regression_test": str(data.get("regression_test") or "")[:12000],
        "edits": [{"path": str(e.get("path") or ""), "find": e.get("find"), "replace": e.get("replace")}
                  for e in edits if isinstance(e, dict)],
        "usage": {"inputTokens": in_tok, "outputTokens": out_tok, "totalTokens": call_tokens, "usd": call_usd},
    }
