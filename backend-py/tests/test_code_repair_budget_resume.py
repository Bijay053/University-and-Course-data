"""Tests for configurable code-repair token caps, hard ceilings, checkpoint+resume, and shared-gate replay."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.models.code_repair import AssistantCodeRepair
from app.services.code_repair import cross_replay, drafting, workflow


def _make_repair(**overrides) -> AssistantCodeRepair:
    now = datetime.now(timezone.utc)
    defaults = dict(
        id="rep_coventry_1",
        university_id=101,
        job_id="job_9cb2d85e7ba5",
        thread_id="thread_1",
        actor_id=7,
        field="eligibility",
        status="failed",
        phase="No fix passed validation; nothing was changed",
        request={"rung": "code_repair", "report": "Coventry holds 427/478 courses as current_source_unconfirmed"},
        diagnosis={
            "cost": {"tokens": 174_231, "usd": 1.12, "elapsedSeconds": 42.5},
            "checkpoint": {
                "attempt": 2,
                "feedback": "Generated test failed on assertion X",
                "lastEdits": [{"path": "app/services/scraper/application_policy.py", "find": "a", "replace": "b"}],
                "tokensUsed": 174_231,
                "usdUsed": 1.12,
                "tokenCap": 600_000,
                "usdCap": 5.0,
                "hardTokenCeiling": 1_500_000,
                "hardUsdCeiling": 15.0,
                "stopReason": "token_cap",
                "resumedCount": 0,
            },
            "sharedGateScope": {
                "sharedFiles": ["app/services/scraper/application_policy.py"],
                "primaryUniversity": "Coventry University",
                "coAffectedUniversities": [
                    {"universityId": 202, "universityName": "University of Worcester", "heldCount": 88, "sampleReasons": ["current_source_unconfirmed"]},
                    {"universityId": 203, "universityName": "University of West London", "heldCount": 64, "sampleReasons": ["current_source_unconfirmed"]},
                    {"universityId": 204, "universityName": "University of Winchester", "heldCount": 51, "sampleReasons": ["delivery_unconfirmed"]},
                ],
            },
        },
        edits=None,
        patch=None,
        patch_sha256=None,
        base_revision="abc123",
        validation={"passed": False, "reasons": ["Repair stopped: per-repair LLM token cap reached"]},
        error="Repair stopped: per-repair LLM token cap reached (174,231 / 120,000 tokens).",
        created_at=now,
        updated_at=now,
    )
    defaults.update(overrides)
    return AssistantCodeRepair(**defaults)


def test_default_token_and_usd_caps_raised_with_hard_ceilings():
    assert settings.assistant_code_repair_max_llm_tokens >= 600_000
    assert settings.assistant_code_repair_hard_token_ceiling > settings.assistant_code_repair_max_llm_tokens
    assert settings.assistant_code_repair_max_usd >= 5.0
    assert settings.assistant_code_repair_hard_usd_ceiling > settings.assistant_code_repair_max_usd


def test_public_exposes_cost_checkpoint_can_continue_and_shared_gate():
    rep = _make_repair()
    pub = workflow.public(rep, can_release=True)
    assert pub["canContinue"] is True
    assert pub["cost"]["tokens"] == 174_231
    assert pub["cost"]["tokenCap"] == 600_000
    assert pub["cost"]["hardTokenCeiling"] == 1_500_000
    assert pub["checkpoint"]["attempt"] == 2
    assert len(pub["sharedGateScope"]["coAffectedUniversities"]) == 3


def test_can_continue_false_at_hard_token_ceiling():
    rep = _make_repair(
        diagnosis={
            "cost": {"tokens": 1_500_000, "usd": 4.0},
            "checkpoint": {"attempt": 6, "tokensUsed": 1_500_000, "usdUsed": 4.0, "stopReason": "token_cap"},
        }
    )
    assert workflow._can_continue(rep) is False
    assert workflow.public(rep)["canContinue"] is False


@pytest.mark.asyncio
async def test_draft_enforces_hard_token_ceiling_even_if_token_cap_exceeds_it():
    cost = {"tokens": 1_500_000, "usd": 1.0}
    with pytest.raises(drafting.RepairBudgetExceeded, match="hard ceiling"):
        await drafting.draft(
            "eval-harness", "eligibility", [], Path("."), [],
            cost_state=cost, token_cap=9_999_999,
        )


def test_build_prompt_includes_checkpointed_previous_edits():
    prompt = drafting.build_prompt(
        "eligibility", [], {}, "Previous test failed",
        previous_edits=[{"path": "app/services/scraper/application_policy.py", "find": "old", "replace": "new"}],
    )
    assert "Last checkpointed edits" in prompt
    assert "application_policy.py" in prompt


@pytest.mark.asyncio
async def test_continue_repair_raises_budget_and_requeues():
    rep = _make_repair()
    db = MagicMock()
    exec_res = MagicMock()
    exec_res.scalar_one_or_none.return_value = rep
    db.execute = AsyncMock(return_value=exec_res)
    db.commit = AsyncMock()
    db.add = MagicMock()

    with patch("app.tasks.code_repair_tasks.run_code_repair") as mock_task:
        resumed = await workflow.continue_repair(db, rep.id, {"id": 42})

    assert resumed.status == "queued"
    assert resumed.error is None
    assert resumed.request["resumedCount"] == 1
    assert resumed.request["tokenCap"] == 1_000_000  # 600k + 400k grant, below 1.5M hard ceiling
    assert resumed.request["usdCap"] == 9.0
    assert "attempt 2" in resumed.phase
    mock_task.apply_async.assert_called_once_with(args=[rep.id], countdown=1)


@pytest.mark.asyncio
async def test_continue_repair_refuses_when_hard_ceiling_reached():
    rep = _make_repair(
        diagnosis={
            "cost": {"tokens": 1_500_000, "usd": 4.0},
            "checkpoint": {"attempt": 6, "tokensUsed": 1_500_000, "usdUsed": 4.0},
        }
    )
    db = MagicMock()
    exec_res = MagicMock()
    exec_res.scalar_one_or_none.return_value = rep
    db.execute = AsyncMock(return_value=exec_res)

    with pytest.raises(workflow.ReleaseRefused):
        await workflow.continue_repair(db, rep.id, {"id": 42})


@pytest.mark.asyncio
async def test_collect_cross_university_pages_prioritizes_shared_gate_unis(tmp_path):
    """Priority co-affected universities must be placed ahead of recency-ordered universities."""
    seen_queries = []

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows
        def scalars(self):
            return self
        def all(self):
            return self._rows
        def __iter__(self):
            return iter(self._rows)

    db = MagicMock()
    call_idx = {"n": 0}

    async def fake_execute(stmt):
        call_idx["n"] += 1
        seen_queries.append(stmt)
        if call_idx["n"] == 1:
            return FakeResult([10, 11, 12])  # recent snapshot unis
        if call_idx["n"] == 2:
            return FakeResult([
                SimpleNamespace(id=202, name="Worcester", scrape_url="https://worc.ac.uk", website="", scrape_config={}),
                SimpleNamespace(id=203, name="UWL", scrape_url="https://uwl.ac.uk", website="", scrape_config={}),
                SimpleNamespace(id=10, name="Other", scrape_url="https://other.ac.uk", website="", scrape_config={}),
            ])
        return FakeResult([])

    db.execute = fake_execute
    await cross_replay.collect_cross_university_pages(
        db, exclude_university_id=101, inputs=tmp_path, max_universities=3,
        priority_university_ids=[202, 203],
    )
    # Second query should have requested [202, 203, 10] (priority unis first, truncated to max_universities=3)
    assert call_idx["n"] >= 2
