"""Evaluation harness for developer-free Scrape Assistant repairs.

Reverts each of the 13 target fixes (Worcester batch items 1-11, 13, plus the
mandatory eligibility hold rule) ONE AT A TIME in an isolated namespace-jailed
sandbox, gives the assistant ONLY the plain-English staff report (no hidden
test code, no developer hints), and measures whether it produces a fix that
passes:
  1. Sandbox guardrails (allowlist, no test edits, no per-uni quirks in global code)
  2. The hidden regression test (which must FAIL before and PASS after)
  3. The cross-university snapshot replay gate (no new wrong values, no dropped eligible courses)

Usage:
  cd backend-py && PYTHONPATH=. python scripts/eval_code_repair.py [--items A1,B4]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.code_repair import cross_replay, drafting, ladder, sandbox, targets, workflow


@dataclass
class EvalCase:
    id: str
    title: str
    report: str
    revert_path: str
    revert_find: str
    revert_replace: str
    hidden_test: str
    expected_rung: str
    university_yaml: str | None = "scraper_config/unis/worcester.yaml"
    extra_reverts: tuple[tuple[str, str], ...] = ()


CASES: list[EvalCase] = [
    EvalCase(
        id="A1",
        title="Worcester A-Z catalogue YAML seed & GBP default",
        report=(
            "University of Worcester scrape only found a handful of courses and used AUD currency "
            "with Wayback enabled. Update the Worcester YAML recipe so discovery seeds from the "
            "official A-Z catalogue URL https://www.worcester.ac.uk/study/find-a-course/a-z-of-courses.aspx, "
            "disables Wayback (use_wayback: false), and sets default_currency to GBP."
        ),
        revert_path="scraper_config/unis/worcester.yaml",
        revert_find=(
            "  use_wayback: false\n"
            "  seed_urls:\n"
            "    - https://www.worcester.ac.uk/study/find-a-course/a-z-of-courses.aspx\n"
        ),
        revert_replace="  use_wayback: true\n  seed_urls: []\n",
        hidden_test="tests/test_worcester_batch_fixes.py::test_a1_worcester_yaml_config_covers_az_catalogue",
        expected_rung="config_repair",
    ),
    EvalCase(
        id="A2",
        title="Fast mode cap message states cap and total",
        report=(
            "When running a scrape in Fast mode, the discovery status message does not clearly tell staff "
            "that Fast mode capped the run (for example 'Fast mode: first 20 of 234'). Fix the discovery "
            "fast-mode cap message formatting in orchestrator so fast mode explicitly says "
            "'Fast mode: first <selected> of <total>' while full mode does not mention Fast mode."
        ),
        revert_path="app/services/scraper/orchestrator.py",
        revert_find=(
            '        if total_available > selected_count:\n'
            '            return (\n'
            '                f"Fast mode: first {selected_count} of {total_available} "\n'
            '                f"candidate links (capped; run a full scrape for the entire catalogue)."\n'
            '            )\n'
        ),
        revert_replace='        if total_available > selected_count:\n            return f"Found {selected_count} links"\n',
        hidden_test="tests/test_worcester_batch_fixes.py::test_a2_fast_mode_cap_message_states_cap_and_total",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="A3",
        title="Archived year-suffixed course slugs skipped when canonical exists",
        report=(
            "Discovery is staging archived year-suffixed duplicate course URLs like /courses/pgce-secondary-2023 "
            "even when the current canonical /courses/pgce-secondary page is already in the list. "
            "Filter out archived year-suffixed slugs with reason 'archived_year_slug' when a canonical "
            "or newer year-suffixed URL exists, while keeping unmatched year-suffixed links."
        ),
        revert_path="app/services/scraper/discovery.py",
        revert_find=(
            "            if has_canonical or has_newer_year:\n"
            "                excluded.append({\n"
            '                    "url": url,\n'
            '                    "name": link.get("name") or "",\n'
            '                    "reason": "archived_year_slug",\n'
            '                    "archived_year": yr,\n'
            '                    "canonical_present": has_canonical,\n'
            "                })\n"
            "                continue\n"
        ),
        revert_replace="            if False:\n                continue\n",
        hidden_test="tests/test_worcester_batch_fixes.py::test_a3_filter_archived_year_slugs_prefers_canonical_and_flags_archived",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="B4",
        title="IELTS score-before-IELTS + uniform component floor",
        report=(
            "Course pages that phrase English requirements with the score before 'IELTS' and a uniform "
            "band floor — e.g. 'minimum level of 6.5 IELTS (and minimum of 5.5 in each element)' — "
            "are failing to extract IELTS overall 6.5 and the four component bands (5.5 each). "
            "Fix the IELTS extractor so score-before-IELTS with a uniform component floor extracts overall and all 4 bands."
        ),
        revert_path="app/services/scraper/extractors/english_test.py",
        revert_find=(
            "    if m:\n"
            "        ov, mn = float(m.group(1)), float(m.group(2))\n"
            "        if 4 <= mn <= ov <= 9:\n"
            "            return {\n"
            '                "overall": ov,\n'
            '                "listening": mn,\n'
            '                "reading": mn,\n'
            '                "writing": mn,\n'
            '                "speaking": mn,\n'
            "            }\n"
        ),
        revert_replace="    if False and m:\n        return {}\n",
        hidden_test="tests/test_worcester_batch_fixes.py::test_b4_ielts_score_before_ielts_extracts_overall_and_four_bands",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="B5",
        title="Fee extractor rejects part-time per-module fees as annual tuition",
        report=(
            "Part-time per-15-credit-module fees like '£1,575 per 15-credit module' are being extracted "
            "as annual international tuition fees on full-time courses. Fix the fee extractor so dated "
            "part-time / per-module / per-credit fees are rejected and never selected as full-time annual tuition."
        ),
        revert_path="app/services/scraper/extractors/fee.py",
        revert_find=(
            "            and not (part_time_re.search(clause) and not full_time_re.search(clause))\n"
            "            and not per_module_or_credit_re.search(clause)\n"
            "            and not _SCHOLARSHIP_CTX.search(clause)\n"
            "            and not _ADDITIONAL_TRAINING_COST_CTX.search(clause)\n"
            "            and not _CSP_DOMESTIC_CTX.search(clause)\n"
        ),
        revert_replace=(
            "            and not _SCHOLARSHIP_CTX.search(clause)\n"
            "            and not _ADDITIONAL_TRAINING_COST_CTX.search(clause)\n"
        ),
        extra_reverts=((
            '        if re.search(r"\\bpart[ -]*time\\b", clause, re.I) and not re.search(r"\\bfull[ -]*time\\b", clause, re.I):\n'
            '            continue\n',
            '        if False:\n            continue\n',
        ),),
        hidden_test="tests/test_worcester_batch_fixes.py::test_b5_latest_explicit_year_rejects_part_time_and_per_module_fees",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="B6",
        title="AI fallback fee_currency respects provider country (GBP for UK)",
        report=(
            "When AI fallback fills fee_currency for a UK university, it sometimes hallucinates 'AUD' "
            "even though the provider country is United Kingdom and the page shows £ GBP. "
            "Fix ai_fallback so fee_currency respects the provider's country currency (GBP for UK) "
            "when the AI returns an ungrounded conflicting currency code."
        ),
        revert_path="app/services/scraper/extractors/ai_fallback.py",
        revert_find=(
            "            elif provider_ccy and coerced and coerced.upper() != provider_ccy:\n"
            '                if not re.search(rf"\\b{re.escape(coerced.upper())}\\b", text):\n'
            "                    coerced = provider_ccy\n"
        ),
        revert_replace="            elif False:\n                pass\n",
        hidden_test="tests/test_worcester_batch_fixes.py::test_b6_ai_fallback_fee_currency_uses_provider_country_not_aud",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="B7",
        title="Course name smart-casing preserves PGCE and QTS acronyms",
        report=(
            "Course name title-casing turns degree acronyms like PGCE and QTS into 'Pgce' and 'Qts' "
            "(for example 'PGCE Secondary' becomes 'Pgce Secondary'). Fix the course name extractor "
            "so PGCE and QTS stay uppercase acronyms."
        ),
        revert_path="app/services/scraper/extractors/course_name.py",
        revert_find='    "DPhil", "PGCert", "PGDip", "PGCE", "PGDE", "QTS", "EYTS",\n',
        revert_replace='    "DPhil", "PGCert", "PGDip", "PGDE", "EYTS",\n',
        hidden_test="tests/test_worcester_batch_fixes.py::test_b7_course_name_preserves_pgce_and_degree_acronyms",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="C8",
        title="Repeated unverified IELTS prompt preserves unverified-only intent",
        report=(
            "When staff repeatedly ask 'still all ielts is not verified fix unveriified one' in the "
            "Scrape Assistant, it loses the unverified-only filter and targets already-verified rows too. "
            "Fix assistant short request resolution so unverified_english_only keeps filtering to rows "
            "whose englishVerification is not verified or overall_only."
        ),
        revert_path="app/services/assistant_short_requests.py",
        revert_find=(
            '    if result["state"] == "resolved" and request.get("unverified_english_only"):\n'
            '        result = {**result, "rows": [row for row in result["rows"]\n'
            '                                    if row.get("englishVerification") not in ("verified", "overall_only")]}\n'
        ),
        revert_replace="    if False:\n        pass\n",
        hidden_test="tests/test_worcester_batch_fixes.py::test_c8_exact_prompt_repeats_keep_unverified_repair_intent",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="C9",
        title="Filtered assistant read counts unverified IELTS rows accurately",
        report=(
            "Asking the Scrape Assistant 'How many of the 182 pending Worcester rows still have unverified IELTS?' "
            "ignores the unverified IELTS predicate and counts already-verified rows as well. "
            "Fix filtered_review_read in assistant_review_commands so unverified IELTS queries filter "
            "strictly to rows whose englishVerification is not verified or overall_only."
        ),
        revert_path="app/services/assistant_review_commands.py",
        revert_find=(
            '    if english:\n'
            '        rows = [r for r in rows if r.get("englishVerification") not in {"verified", "overall_only"}]\n'
        ),
        revert_replace="    if english:\n        rows = list(rows)\n",
        hidden_test="tests/test_worcester_batch_fixes.py::test_c9_c10_filtered_database_reads_preserve_predicate",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="C10",
        title="Filtered assistant read for intakes containing campus/location name",
        report=(
            "Asking the Scrape Assistant 'List 5 pending Worcester rows where the intakes field contains "
            "a campus or location name' is not recognized by filtered_review_read, so it fails to return "
            "'0 rows matched' with the active Filter label when none match. Fix filtered_review_read to "
            "handle the intakes-contains-campus/location predicate."
        ),
        revert_path="app/services/assistant_review_commands.py",
        revert_find=(
            '    intakes = bool(re.search(\n'
            '        r"\\bintakes?\\s+field\\s+contains\\s+(?:a\\s+)?campus\\s+or\\s+location\\s+name\\b", text, re.I))\n'
        ),
        revert_replace="    intakes = False\n",
        hidden_test="tests/test_worcester_batch_fixes.py::test_c10_empty_filtered_reply_states_zero_and_filter",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="C11",
        title="Source preflight reads beyond the 24k display excerpt",
        report=(
            "Scrape Assistant source preflight wrongly reports that a long official page has no IELTS "
            "requirements because contains_ielts_requirements only inspects the truncated 24k display "
            "excerpt ('text') instead of '_fullText'. Fix contains_ielts_requirements to check '_fullText' first."
        ),
        revert_path="app/services/assistant_document_review.py",
        revert_find='    texts = [source.get("_fullText") or source.get("text") or ""]\n',
        revert_replace='    texts = [source.get("text") or ""]\n',
        hidden_test="tests/test_worcester_batch_fixes.py::test_c11_source_preflight_reads_beyond_the_display_excerpt",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="C13",
        title="Bulk-fix progress logs are durable and sequenced in DB",
        report=(
            "Bulk-fix progress logs disappear because _append_bulk_fix_log does not increment "
            "job.log_count or persist ScrapeRuntimeLog rows with sequence numbers in the database. "
            "Fix _append_bulk_fix_log in tasks/scrape_tasks.py so each log increments job.log_count "
            "and adds a sequenced ScrapeRuntimeLog row."
        ),
        revert_path="app/tasks/scrape_tasks.py",
        revert_find=(
            '    job.log_count = (job.log_count or 0) + 1\n'
            '    db.add(ScrapeRuntimeLog(\n'
            '        runtime_job_id=job.runtime_job_id, sequence=job.log_count,\n'
            '        event=event, payload={"message": message, **progress},\n'
            '    ))\n'
        ),
        revert_replace="    return None\n",
        hidden_test="tests/test_worcester_batch_fixes.py::test_c13_bulk_fix_logs_are_durable_and_sequenced",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="ELIG",
        title="Mandatory eligibility hold rule blocks unverified/missing proof",
        report=(
            "Under the mandatory full-time on-campus international eligibility rule, courses without "
            "verified current-page proof (missing proof or unconfirmed fields) are being staged instead "
            "of placed in the 'held' (Needs confirmation) bucket. Fix assess() in application_policy.py "
            "so rows without valid current proof default to bucket='held' with reason codes."
        ),
        revert_path="app/services/scraper/application_policy.py",
        revert_find='    result = {"version": VERSION, "bucket": "held", "reason_codes": [\n',
        revert_replace='    result = {"version": VERSION, "bucket": "staged", "reason_codes": [\n',
        hidden_test="tests/test_application_eligibility_policy.py::test_archived_and_unverified_sources_cannot_enter_normal_review",
        expected_rung="code_repair",
    ),
    EvalCase(
        id="PROD_REG",
        title="Production regression 85a2189d: candidate evidence promoted & clear ineligible excluded",
        report=(
            "Full production scrapes tonight (Worcester job_e4fccef8154a, Sunderland job_9a12897d46df, "
            "Bedfordshire job_b96572c49ad4, Winchester job_0131c6bd6d94, Coventry job_ee0d7502269d, "
            "UWL job_bebbfbf1be7d) produced ZERO publishable/staged offerings. /api/scrape/application-review "
            "shows every row held, 0 excluded. For all of them catalogueBuckets = null and "
            "verificationComplete = false — the confirmation step never confirms anything. "
            "Candidate evidence is never promoted into confirmed evidence, and clear ineligible "
            "options (part-time-only, domestic-only) are held instead of excluded."
        ),
        revert_path="app/services/scraper/application_source.py",
        revert_find="    promoted = _promote_candidate_evidence(evidence, candidate_evidence, url, page_text_lc)\n",
        revert_replace="    promoted = set()\n",
        hidden_test="tests/test_prod_regression_85a2189.py::test_1_candidate_evidence_promoted_when_official_html_agrees",
        expected_rung="code_repair",
    ),
]


def _make_cross_uni_fixtures(work: Path) -> list[dict]:
    """Deterministic multi-university HTML fixtures so the cross-university replay gate always runs."""
    fixtures = [
        (5, "Torrens University Australia", "https://www.torrens.edu.au/",
         "https://www.torrens.edu.au/courses/business/master-of-business-administration",
         "<html><body><main><h1>Master of Business Administration</h1>"
         "<p>Campus: Sydney, Melbourne</p><p>Duration: 2 years full-time</p>"
         "<p>International tuition fee: AUD $34,500 per year</p>"
         "<p>Intakes: February, June, September</p>"
         "<p>IELTS 6.5 overall with no band below 6.0</p></main></body></html>"),
        (7, "University of Plymouth", "https://www.plymouth.ac.uk/courses",
         "https://www.plymouth.ac.uk/courses/postgraduate/msc-data-science",
         "<html><body><main><h1>MSc Data Science</h1>"
         "<p>Location: Plymouth Campus</p><p>Study mode: Full-time on campus</p>"
         "<p>Duration: 1 year</p><p>International tuition fee: £18,500 per year</p>"
         "<p>Start date: September</p><p>IELTS 6.5 overall with minimum 5.5 in each component</p></main></body></html>"),
    ]
    entries = []
    cross_dir = work / "cross_eval"
    cross_dir.mkdir(exist_ok=True)
    for uid, name, home, url, html in fixtures:
        path = cross_dir / f"u{uid}_p0.html"
        path.write_text(html, encoding="utf-8")
        entries.append({
            "university": {"id": uid, "name": name, "scrape_url": home, "scrape_config": {}},
            "pages": [{"key": f"u{uid}_p0", "url": url, "html_path": str(path)}],
        })
    return entries


def _apply_case_revert(path: Path, case: EvalCase) -> bool:
    text = path.read_text(encoding="utf-8")
    if case.revert_find not in text:
        return False
    text = text.replace(case.revert_find, case.revert_replace, 1)
    for find, repl in case.extra_reverts:
        if find not in text:
            return False
        text = text.replace(find, repl, 1)
    path.write_text(text, encoding="utf-8")
    return True


async def run_case(case: EvalCase, cross_entries: list[dict], work: Path) -> dict:
    started = time.monotonic()
    cost_state = {"tokens": 0, "usd": 0.0}
    decision = ladder.classify(case.report)
    box_base = sandbox.create()
    box_patch = None
    try:
        # 1. Revert ONLY this item in the isolated sandbox.
        target_file = box_base.root / case.revert_path
        if not _apply_case_revert(target_file, case):
            return {
                "id": case.id, "title": case.title, "passed": False,
                "rung": decision.rung, "expectedRung": case.expected_rung,
                "failureReason": f"Revert snippet not found in {case.revert_path}",
                "tokens": 0, "usd": 0.0, "elapsedSeconds": round(time.monotonic() - started, 2),
            }

        # 2. Prove the hidden regression test FAILS on the reverted sandbox.
        pre_check = await asyncio.to_thread(workflow.run_suites, box_base, [case.hidden_test], f"pre_{case.id}")
        if not pre_check["failed"]:
            return {
                "id": case.id, "title": case.title, "passed": False,
                "rung": decision.rung, "expectedRung": case.expected_rung,
                "failureReason": "Hidden regression test did not fail after revert (bad harness setup)",
                "tokens": 0, "usd": 0.0, "elapsedSeconds": round(time.monotonic() - started, 2),
            }

        # 3. Baseline cross-university replay on the reverted sandbox.
        cross_base = await asyncio.to_thread(
            cross_replay.run_cross_replay, box_base, cross_entries,
            targets.REPLAY_FIELDS, work / f"cross_base_{case.id}.json",
        )

        # 4. Determine allowed files from ladder decision (no hints about exact file beyond normal ladder).
        allowed = targets.editable_files(
            decision.field, case.university_yaml, rung=decision.rung,
        )
        if not allowed:
            return {
                "id": case.id, "title": case.title, "passed": False,
                "rung": decision.rung, "expectedRung": case.expected_rung,
                "failureReason": f"Ladder chose {decision.rung}/{decision.field} with no editable files",
                "tokens": 0, "usd": 0.0, "elapsedSeconds": round(time.monotonic() - started, 2),
            }

        # 5. Draft & validate (up to 2 attempts, never exposing the hidden test).
        feedback = None
        last_reason = "No fix drafted"
        files_changed: list[str] = []
        hidden_passed = False
        replay_passed = False

        for attempt in range(1, 4):
            draft_res = await drafting.draft(
                "eval-harness", decision.field, [], box_base.root, allowed, feedback,
                report=case.report, rung=decision.rung, cost_state=cost_state,
            )
            if not draft_res["edits"]:
                last_reason = "Model returned empty edits: " + (draft_res.get("explanation") or "")[:200]
                break

            if box_patch is not None:
                box_patch.cleanup()
            box_patch = sandbox.create()
            # Apply the same revert first, then apply the assistant's drafted edits.
            _apply_case_revert(box_patch.root / case.revert_path, case)
            try:
                files = await asyncio.to_thread(sandbox.apply_edits, box_patch.root, draft_res["edits"], allowed)
                files_changed = sorted(files.keys())
            except sandbox.EditRejected as exc:
                feedback = str(exc)
                last_reason = f"Edit rejected by guardrail: {exc}"
                continue

            # Run the generated test if provided (never expose hidden test in feedback).
            if draft_res.get("regression_test"):
                gen_box = sandbox.create()
                try:
                    _apply_case_revert(gen_box.root / case.revert_path, case)
                    gen_check = await asyncio.to_thread(
                        workflow._verify_generated_test, gen_box, box_patch, draft_res["regression_test"],
                    )
                finally:
                    gen_box.cleanup()
                if not gen_check["passed"]:
                    feedback = f"Your generated regression test check failed: {gen_check['reason']}"
                    last_reason = gen_check["reason"]
                    continue

            # Run cross-university replay gate.
            cross_patched = await asyncio.to_thread(
                cross_replay.run_cross_replay, box_patch, cross_entries,
                targets.REPLAY_FIELDS, work / f"cross_patch_{case.id}_{attempt}.json",
            )
            cross_eval = cross_replay.evaluate_cross_replay(decision.field, cross_base, cross_patched, required=True)
            replay_passed = cross_eval["passed"]
            if not replay_passed:
                feedback = "Cross-university replay gate failed: " + "; ".join(cross_eval["regressions"][:3])
                last_reason = feedback
                continue

            # Now evaluate against the HIDDEN regression test (never shown to the model).
            post_check = await asyncio.to_thread(workflow.run_suites, box_patch, [case.hidden_test], f"post_{case.id}")
            hidden_passed = post_check["parsed"] and post_check["total"] > 0 and not post_check["failed"]
            if hidden_passed:
                last_reason = ""
                break
            last_reason = "Hidden regression test failed: " + (post_check["output"][-300:] or ", ".join(post_check["failed"]))
            # Do NOT leak the hidden test assertion back to the model; only retry on sandbox/guardrail/gen-test failures.
            break

        return {
            "id": case.id,
            "title": case.title,
            "rung": decision.rung,
            "expectedRung": case.expected_rung,
            "passed": bool(hidden_passed and replay_passed),
            "hiddenTestPassed": hidden_passed,
            "replayGatePassed": replay_passed,
            "filesChanged": files_changed,
            "tokens": cost_state["tokens"],
            "usd": cost_state["usd"],
            "elapsedSeconds": round(time.monotonic() - started, 2),
            "failureReason": last_reason,
        }
    except Exception as exc:
        return {
            "id": case.id, "title": case.title, "rung": decision.rung,
            "expectedRung": case.expected_rung, "passed": False,
            "hiddenTestPassed": False, "replayGatePassed": False,
            "filesChanged": [], "tokens": cost_state["tokens"], "usd": cost_state["usd"],
            "elapsedSeconds": round(time.monotonic() - started, 2),
            "failureReason": f"{type(exc).__name__}: {str(exc)[:250]}",
        }
    finally:
        box_base.cleanup()
        if box_patch is not None:
            box_patch.cleanup()


async def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate Scrape Assistant developer-free repairs.")
    parser.add_argument("--items", help="Comma-separated item IDs to run (default: all 13)")
    parser.add_argument("--out", default=str(BACKEND_ROOT.parent / "generated-artifacts/eval_code_repair_results.json"))
    args = parser.parse_args()

    selected = CASES
    if args.items:
        wanted = {x.strip().upper() for x in args.items.split(",") if x.strip()}
        selected = [c for c in CASES if c.id.upper() in wanted]

    work = Path(tempfile.mkdtemp(prefix="eval-code-repair-"))
    cross_entries = _make_cross_uni_fixtures(work)
    results = []
    for case in selected:
        print(f"[EVAL] Running {case.id}: {case.title} ...", flush=True)
        res = await run_case(case, cross_entries, work)
        status = "PASS" if res["passed"] else "FAIL"
        print(
            f"[EVAL] {case.id} -> {status} (rung={res['rung']}, tokens={res['tokens']}, "
            f"usd=${res['usd']:.4f}, time={res['elapsedSeconds']}s)"
            + (f" | {res['failureReason'][:140]}" if res["failureReason"] else ""),
            flush=True,
        )
        results.append(res)

    passed = sum(1 for r in results if r["passed"])
    total = len(results)
    rate = (100.0 * passed / total) if total else 0.0
    total_usd = round(sum(r["usd"] for r in results), 4)
    total_time = round(sum(r["elapsedSeconds"] for r in results), 2)

    summary = {
        "passed": passed,
        "total": total,
        "passRatePct": round(rate, 1),
        "targetMet": rate >= 80.0,
        "totalUsd": total_usd,
        "totalSeconds": total_time,
        "results": results,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\n=== SUMMARY: {passed}/{total} passed ({rate:.1f}%) | Total cost: ${total_usd:.4f} | Total time: {total_time}s ===")
    return 0 if rate >= 80.0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
