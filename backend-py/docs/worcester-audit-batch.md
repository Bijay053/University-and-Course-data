# Worcester audit batch: implementation and verification

## Scope and limits

These changes are in development only. No course was approved or published, no production release was performed, and no production course data was edited.

The full production Worcester scrape and the four signed-in assistant prompts have **not** been run with this code. The development database has no Worcester university; development Redis is stopped and its Celery worker failed after losing Redis. These services were not restarted to consume unrelated queued work. Browser automation was unavailable; the preview correctly showed the email-OTP login page. Signed-in history-card layout remains unverified.

The assistant's general ability to diagnose and repair all 17 software defects is **not implemented or certified** by these changes. Existing field-repair and catalogue-repair flows remain, and the four requested assistant scenarios have local regression coverage. They still require signed-in acceptance against the intended review.

## Before/after evidence

- New filtered-read regressions initially failed because the handler did not exist. They now check the count, IDs, predicate, empty result and read-only response through the read-command dispatcher.
- New grouped-count, action-error, heading and release-badge regressions initially failed and now pass.
- The new shared-progress browser-component test initially displayed `0/0` rather than the slot's `0/20`; it now passes.
- The full fee-extractor regression initially reproduced a per-module amount labelled Annual even after the latest-year helper was fixed. The candidate and term guards now prevent this fallback.
- The expanded worker suite caught ten crash/stop/resume failures introduced by reading an expired log sequence after rollback. Explicit asynchronous reload corrected them.
- IELTS routing and full-source reading already had fixes in the preceding Worcester work. Their current passing regressions are not claimed as newly failing tests in this batch.

## Item matrix

Paths below are relative to `backend-py/app` unless prefixed `portal`.
Batch test names refer to `tests/test_worcester_batch_fixes.py`.

| Item | Cause or finding | Implementation | Regression | Result |
|---|---|---|---|---|
| 1 | Bounded discovery did not establish A–Z coverage or account for every URL | `services/scraper/catalogue_inventory.py`, `orchestrator.py`, Worcester YAML | `test_a1_a2_static_catalogue_enumerates_before_fast_cap`; `test_a1_catalogue_outcome_reconciliation_never_hides_unaccounted_urls` | Local pass; live reader enumerated 234 links; full job coverage unverified |
| 2 | A fast sample could be described as the catalogue total | `orchestrator.py`, catalogue inventory | `test_a2_fast_mode_cap_message_states_cap_and_total` | Local pass |
| 3 | An old year alone did not prove archival status | `discovery.py`, opt-in YAML setting, inventory flags | `test_a3_filter_archived_year_slugs_prefers_canonical_and_flags_archived` | Local pass; all ten dated URLs still appear in the live catalogue and were retained/flagged |
| 4 | Overall-before-IELTS wording needed component-aware extraction | Existing Worcester source and English extractors | `test_b4_ielts_score_before_ielts_extracts_overall_and_four_bands`; existing Worcester source suite | Pass; prior source fix retained |
| 5 | Latest-year selection and later generic candidates could choose part-time/module prices | `services/scraper/extractors/fee.py` | `test_b5_latest_explicit_year_rejects_part_time_and_per_module_fees`; `test_b5_full_fee_extractor_never_labels_part_time_module_fee_annual` | Local pass; no full-job zero-invalid-fee claim |
| 6 | AI fallback inferred a generic default rather than provider currency | `ai_fallback.py`, `pipelines/single_course.py` | `test_b6_ai_fallback_fee_currency_uses_provider_country_not_aud` | Local pass |
| 7 | Slug title-casing lost award acronyms | `course_name.py`, `discovery.py` | `test_b7_course_name_preserves_pgce_and_degree_acronyms` | Local pass |
| 8 | Verification-status requests must precede generic malformed-value handling | Existing `assistant_unverified_english.py` routing | `test_c8_exact_prompt_repeats_keep_unverified_repair_intent`; unverified-English suite | Three repeated local parses select only the unverified cohort; live action unverified |
| 9 | Generic status totals discarded the IELTS predicate | `services/assistant_review_commands.py` | `test_c9_c10_filtered_database_reads_preserve_predicate` | Local dispatcher pass |
| 10 | Generic reply could format an empty count list as `database: .` | Same read-command handler | Above dispatcher test; `test_c10_empty_filtered_reply_states_zero_and_filter` | Local pass; count, IDs and filter shown |
| 11 | Display excerpts must not determine whether a whole supplied source contains IELTS | Existing full-text source handling | `test_c11_source_preflight_reads_beyond_the_display_excerpt`; `test_assistant_reads_accordion_before_removing_scripts` in Worcester source suite | Local pass; prior source fix retained |
| 12 | Informational partial-repair outcomes populated both summary and error | `services/assistant_action_result.py`, assistant router | `test_c12_review_warning_is_not_an_action_error` | Local pass; true error states retain their error |
| 13 | Bulk fixes had no normal persisted per-course/progress logs and history displayed newly staged rows | `tasks/scrape_tasks.py`, scrape router, portal scraping page | `test_c13_bulk_fix_logs_are_durable_and_sequenced`; worker crash/stop/resume suite | Local pass; history now reports updated existing rows |
| 14 | Initial load and approval refresh fetched every university's courses separately | `routers/courses.py`, OpenAPI, portal scraping page | `test_d14_coverage_uses_one_grouped_active_course_query` | Local pass; development endpoint returned aggregate counts for 94 universities |
| 15 | Cohort heading contained one award's name | `portal/src/components/approved-qualification-cohorts.tsx` | `test_d15_heading_is_not_a_named_cohort` | Source regression pass |
| 16 | Slot and diagnosis polled separate progress snapshots | Portal job card and live diagnosis | `uses the slot's progress for the same job instead of a stale diagnosis total` | Component pass |
| 17 | Long release revisions could overflow a flexible history row | Portal scraping page | `test_d17_release_hash_wraps_inside_history_card` | Source regression pass; signed-in visual check outstanding |

## Live catalogue observation

The configured reader fetched the official A–Z page and returned **234 distinct course URLs**. Ten still had year suffixes, including the MBA, Law with Politics and PGCE routes. None had a matching current alternative in that fetched A–Z inventory, so none was silently removed.

Inventory completeness is explicit: capped, errored and unaccounted URLs do not certify a complete result. Discovery exclusions are not added to completed extraction skip counters.

## Assistant evaluation prompts

These are acceptance inputs, not a claim they ran successfully in production:

| Scenario | Prompt | Expected handler or operation | Evidence required |
|---|---|---|---|
| 8 | `still all ielts is not verified fix unveriified one` | Existing unverified-English parser → scoped `fix_fields` action | Repeat three times; target only the current review's unverified IDs; preserve verified and unrelated fields |
| 9 | `How many of the 182 pending Worcester rows still have unverified IELTS?` | Filtered database-only read | Actual matched count and row IDs, not a repetition of 182; no action or source fetch |
| 10 | `List 5 pending Worcester rows where the intakes field contains a campus or location name` | Filtered database-only read | Up to five matching rows with IDs and stored intake values; explicit zero if none |
| 11 | Supply the exact official Worcester course URL and ask to verify its English requirements | Existing source reader and scoped field/document workflow | Read the complete materialized course-owned source, retain exact course/option identity, and cite the actual overall and component wording |

Field repairs for 4–6 use the existing source-backed field re-extraction operation. Missing-course recovery for 1–3 uses the existing confirmed catalogue-repair/review flow. Items 12–17 are software behavior changes; the existing extractor-only self-repair workflow must not be represented as capable of autonomously patching or releasing these frontend/API changes.

## Checks

- The final combined Python regression run passed **352 tests**. A subsequent batch-only run passed **20 tests**, including the final dispatcher and full-text preflight checks.
- The selected portal component suites passed **106 tests**.
- Portal typecheck and targeted API-client/Zod library builds passed.
- API generation completed. Its chained workspace-wide typecheck reported unrelated missing Node types and OpenAI helper errors; those were not fixed as part of this batch.
- Development API and portal restarted successfully. Aggregate count HTTP smoke test passed.

## Remaining acceptance

1. Run a fresh full Worcester scrape through the supported authenticated flow, without approving or publishing courses.
2. Examine every catalogue URL outcome and resolve any `unaccounted` classification; do not substitute link counts for eligible-course or field-accuracy claims.
3. Check stored overall/component consistency and annual-fee evidence on the resulting complete review.
4. Run prompts 8–11 in that exact signed-in review and inspect persisted actions and audit records.
5. Verify history layout at desktop/mobile sizes while signed in.
6. Implement and evaluate any still-required self-repair capabilities beyond the existing field and catalogue operations.
