"""Ask the model for a bounded extractor/YAML change from stored-page evidence.

The model only proposes text edits. It never runs code, sees credentials or
touches the live tree; every proposal is applied and judged in a sandbox.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from app.services.assistant_field_anomalies import LABELS

SYSTEM = """You fix bugs in a Python web-scraper's field extractors.
You receive: the field that is wrong, real retained course pages (HTML excerpts),
the wrong value the current extractor produces for each page, and the full text of
the only files you may change (shared extractor modules and possibly the
university's YAML recipe).

Return JSON: {"diagnosis": str, "edits": [{"path": str, "find": str, "replace": str}],
"explanation": str}.
Rules:
- Each "find" must be copied exactly from the given file and occur exactly once.
- Make the smallest general fix: stop the extractor capturing non-field text. Never
  hard-code a specific course, URL or expected value. Prefer cleaning/stopping at
  boundaries over adding new sources.
- Do not add imports other than re; do not use eval/exec/open/os/sys/subprocess/network.
- A YAML change is preferred when the problem is specific to this university's page
  layout and the recipe already has a suitable option; a code change when the shared
  extractor is wrong for every site.
- It is acceptable for the field to become empty when the page has no genuine value.
- If you cannot produce a safe fix, return "edits": [] and explain why.
"""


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


def build_prompt(field: str, examples: list[dict], files: dict[str, str], feedback: str | None) -> str:
    parts = [f"Field: {field} ({LABELS.get(field, field)})", "", "Failing pages:"]
    for item in examples[:6]:
        parts.append(json.dumps({
            "url": item["url"],
            "storedValue": item.get("stored"),
            "currentExtractorValue": item.get("baseline"),
            "problem": item.get("reason"),
        }, default=str))
        parts.append("HTML excerpt: " + _excerpt(item["html"], item.get("baseline") or item.get("stored")))
        parts.append("")
    for path, text in files.items():
        parts.append(f"===== FILE {path} =====")
        parts.append(text)
    if feedback:
        parts.append("")
        parts.append("Your previous attempt was rejected by the sandbox:\n" + feedback[:4000])
    return "\n".join(parts)


async def draft(thread_id: str, field: str, examples: list[dict], root: Path,
                allowed: list[str], feedback: str | None = None) -> dict:
    """Return {"diagnosis", "edits", "explanation"}; raise on budget/provider failure."""
    from app.config import settings
    from app.database import AsyncSessionLocal
    from app.services.ai.openai_client import _MODEL, _client
    from app.services.scrape_agent_v2.spend import reserve, settle

    files = {path: (root / path).read_text(encoding="utf-8") for path in allowed}
    user = build_prompt(field, examples, files, feedback)
    client = _client()
    if client is None:
        raise RuntimeError("The AI connection is not configured, so no repair could be drafted.")
    receipt, prices = await reserve(AsyncSessionLocal, settings, thread_id, _MODEL,
                                    {"system": SYSTEM, "user": user})
    response = await client.with_options(max_retries=0).responses.create(
        model=_MODEL, input=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
        text={"format": {"type": "json_object"}}, reasoning={"effort": "medium"},
        max_output_tokens=12000, store=False, service_tier="default", timeout=240,
    )
    await settle(AsyncSessionLocal, receipt, prices, response.usage)
    if response.status != "completed":
        raise RuntimeError("The model did not finish drafting a repair.")
    try:
        data = json.loads(response.output_text or "")
    except json.JSONDecodeError as exc:
        raise RuntimeError("The drafted repair was not valid JSON.") from exc
    edits = data.get("edits") if isinstance(data.get("edits"), list) else []
    return {
        "diagnosis": str(data.get("diagnosis") or "")[:2000],
        "explanation": str(data.get("explanation") or "")[:2000],
        "edits": [{"path": str(e.get("path") or ""), "find": e.get("find"), "replace": e.get("replace")}
                  for e in edits if isinstance(e, dict)],
    }
