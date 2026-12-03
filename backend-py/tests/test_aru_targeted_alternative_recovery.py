import ast
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.services.scraper.extractors import aru_linked_english as aru
from app.services.scraper.extractors.aru_alternative_recovery import FIELDS, recover_course_alternatives_only
from app.services.assistant_action_scope import fence_reply
from app.services.scrape_assistant_tools import SourceReadError, public_request
from tests.test_aru_alternative_english import POLICY
from tests.test_aru_linked_english import URL, page


@pytest.fixture(autouse=True)
def empty_policy_cache():
    aru._POLICIES.clear()
    yield
    aru._POLICIES.clear()


@pytest.mark.asyncio
async def test_source_only_path_returns_all_twelve_selected_fields_without_ielts():
    fetch = AsyncMock(side_effect=lambda url: POLICY if url == aru.POLICY_URL else page())
    result = await recover_course_alternatives_only(URL, "Banking and Finance MBA", FIELDS, fetch=fetch)
    assert result and "error" not in result
    assert set(result["payload"]) == FIELDS | {"extraction_method"}
    assert result["payload"]["pte_overall"] == 61
    assert result["payload"]["toefl_overall"] == 88
    assert len(result["evidence"]) == 12
    assert all(e["decision_status"] == "selected" and e["source_url"] == aru.POLICY_URL
               for e in result["evidence"])


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,url", [
    ({"ielts_overall"}, URL), ({"international_fee"}, URL),
    (set(), URL), (FIELDS, "https://example.com/study/postgraduate/test"),
])
async def test_unrelated_requests_do_not_fetch(fields, url):
    fetch = AsyncMock()
    assert await recover_course_alternatives_only(url, "Award", fields, fetch=fetch) is None
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_access_refusal_is_terminal_not_a_legacy_fetch_bypass():
    fetch = AsyncMock(side_effect=SourceReadError("robots.txt disallows this source"))
    result = await recover_course_alternatives_only(URL, "Banking and Finance MBA", FIELDS, fetch=fetch)
    assert result["error"] == "official_english_source_unavailable"
    assert result["payload"] == {} and result["evidence"] == []
    assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_requested_subset_cannot_change_other_scores():
    fetch = AsyncMock(side_effect=lambda url: POLICY if url == aru.POLICY_URL else page())
    result = await recover_course_alternatives_only(URL, "Banking and Finance MBA", {"pte_overall"}, fetch=fetch)
    assert set(result["payload"]) == {"pte_overall", "extraction_method"}
    assert {e["field_key"] for e in result["evidence"]} == {"pte_overall"}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, 41, float("inf"), float("nan"), True, "35"])
async def test_source_timeout_cannot_disable_bounds(value):
    with pytest.raises(ValueError, match="timeout"):
        await public_request(URL, timeout_seconds=value)


@pytest.mark.parametrize("fields", [["ielts_overall"], ["ielts_overall", "pte_overall"], []])
def test_preserve_ielts_cannot_authorize_an_ielts_action(fields):
    action = {"kind": "fix_fields", "state": "proposed", "fields": fields}
    reply = {"content": "Prepared", "actions": [action]}
    fence_reply(reply, "Correct PTE and TOEFL requirements for row 60830 using "
                "https://www.aru.ac.uk/study/postgraduate/theology. Preserve IELTS and all other fields.")
    assert action["state"] == "error"
    assert "PTE/TOEFL were requested" in reply["content"]


def test_requested_alternative_fields_remain_authorized():
    action = {"kind": "fix_fields", "state": "proposed", "fields": sorted(FIELDS)}
    fence_reply({"content": "Prepared", "actions": [action]},
                "Correct PTE and TOEFL requirements for row 60830. Preserve IELTS.")
    assert action["state"] == "proposed"


def test_actual_repair_uses_source_only_recovery_before_general_extraction():
    tree = ast.parse(Path("app/routers/scrape.py").read_text())
    call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name) and n.func.id == "recover_course_alternatives_only")
    general = next(n for n in ast.walk(tree) if isinstance(n, ast.Call)
                   and isinstance(n.func, ast.Name) and n.func.id == "_extract_only")
    assert call.lineno < general.lineno
