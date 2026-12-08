# English-score routing release handoff

## Status

**Outcome (2026-12-07, read-only production inspection):** the two-file
candidate was **not** published separately because it was no longer needed.
Production checkout, `origin/main`, and both running services (API and Celery)
were at `b88698796eaeae218d7600a4489ba8e0a8a47e45`, and the latest two guarded
release manifests were `completed`. The production copies of both approved
files already matched the newer workspace versions (`87aca2ee…`, `0709607d…`).
In the running code, the original prompt and the "all courses" follow-up both
route to `fix_fields` with only `english_requirements` at review scope.

The original ARU prompt was **not** resubmitted. Before this task ran, staff had
already used the signed-in assistant on this review for English-requirement
fixes (3 Dec: 11 + 47 + 25 selected rows, with value corrections saved) and two
identical "verify ielts" runs (4 Dec: 23 rows each, 0 confirmed, 21 with no
confirmed progress, 2 failed). Since then most of the 337-row cohort had been
approved (ARU: 275 approved, 32 pending, 64 rejected), so the snapshotted
cohort no longer existed. A further submission would only have repeated work
already done, without new evidence. Any further check of the remaining pending
rows should be made as a new staff request.

### Original preparation status

**User requested preparation-only closure. Seven regression failures were
investigated and addressed locally; full-project validation remains required.**

Prepared and verified only. **Not published, not deployed, and no production
assistant request submitted by this background task.** Production deployment
is prohibited from the isolated task branch; the release and live repair remain
unfinished work for the main project after its changes are merged.

The user already approved releasing the fix and retrying the English-requirements
request. Do not interpret this preparation document as evidence that either
operation ran.

## Completion-check investigation

The configured command `cd backend-py && scripts/run_full_scraper_regression.sh`
ran and failed: **7 failed, 10,475 passed, 109 skipped, 30 deselected**. It was
not skipped or treated as a pass. All other configured completion checks,
including the completion code review, passed.

The failing tests were:

- `test_assistant_existing_field_repair.py::test_named_ielts_correction_rechecks_existing_scores_but_missing_only_does_not`
  (the missing-IELTS-bands parameter)
- `test_assistant_name_cleanup.py::test_normal_server_autorun_applies_all_names_once_and_provides_a_fenced_undo`
- `test_location.py::test_aru_course_header_location_is_restricted_to_public_detail_urls`
- `test_stage_evidence_and_review.py::test_ulaw_sqe2_normal_and_review_fix_keep_pdf_proof`
  (both parameter cases)
- `test_stage_evidence_and_review.py::test_winchester_analyze_targets_and_reextract_persists_owned_fields`
- `test_uel_current_layout_reextract.py::test_selected_route_reextract_is_scoped_and_clears_missing_owned_ielts`

The user subsequently authorized investigating these seven failures. All seven
reproduced in focused runs; they were not merely caused by the full suite's
execution order.

Findings and local corrections:

- Missing-only IELTS instructions were incorrectly marked for full rechecking.
  Preserve their missing-only behavior instead.
- Removing intake dates from course names was intercepted as removing pending
  course records. Route this to the existing name-cleanup handler instead, with
  explicit negative tests for the pending-removal classifier.
- The ARU URL-guard test still expected the old two-item private helper result.
  Its actual guarded reader now also returns evidence method and quotation.
- The Winchester mocked name/location proof omitted the confidence required by
  the final write guard. Supply the complete selected-source evidence fixture;
  do not lower the production evidence threshold.
- Both SQE2 parameter cases expected an unavailable PDF to erase previously
  verified English scores. Preserve the existing values and their selected
  official PDF evidence, keep the unavailable-source warning, and correct the
  outdated destructive expectation.
- The UEL test expected removal of the current route's requirements panel to
  erase stored scores. Missing source content is not selected proof of
  nonpublication. Preserve the existing values and report no progress; continue
  rejecting the sibling route's requirements.

The focused affected regression run passed **154 tests**. Both SQE2 parameter
cases also passed after adding an assertion that the selected official PDF
evidence remains saved when the PDF becomes unavailable. The configured full
scraper regression is a separate completion gate: use its terminal result, not
this focused count, as evidence of full-project validation.

These investigation changes are local verification/safety fixes, **not** an
expansion of the approved two-file AWS release below. Reconcile them separately
before any future deployment; do not deploy the workspace HEAD.

The completion review additionally identified an inherited unsafe part-time
category-removal dispatch. Local hardening now requires a complete supported
instruction, checks execution/preview controls and the exact saved user turn,
and requires automatic execution to be enabled. Unsupported named restrictions
cannot become university-wide removals. Persistence tests prove that read-only,
preview-only, named-subset and disabled-execution requests preserve all records
without audit or feedback writes. These changes remain outside the frozen
two-file AWS candidate as well.

A subsequent completion review identified two related inherited bypasses, also
addressed locally:

- Online category removal no longer treats an unmatched subject restriction as
  every university record. Unsupported qualifiers are rejected before stored-mode
  removal or page checks; exact course/row/URL selectors retain their narrow scope.
- Location-label removal checks the latest saved user turn and execution controls.
  Disabled automatic execution and batches over ten produce a proposed action,
  not immediate edits. Only the separate confirmation route can confirm that
  proposal; small explicitly authorized automatic requests still work directly.

Persistence coverage verifies unchanged course rows, selected location evidence
and audit logs without authorization, and verifies bulk preview, explicit
confirmation and undo. These changes likewise do not alter the frozen candidate.

## Exact scope and provenance

Observed GitHub production branch:
`921cf9e19658636f21ab5a9bc85c0986f5ea9d5d`.

Observed baseline tree:
`45523fbc5c3667b737af77ab304d49967810fbfc`.

Prepared target tree:
`eb37c596e561127d4b6149e4511c5dceea5dc4e8`.

Only these two files belong in the narrow AWS release:

| Path | Approved SHA-256 |
| --- | --- |
| `backend-py/app/services/assistant_short_requests.py` | `342528ed05b54f5fc4160f60b9a8180045b8e1e053311cb5ae422ae66f14cd6e` |
| `backend-py/tests/test_assistant_short_prompt_table.py` | `2387af5fda71ad84933791e64300328d9ecc66d31deba7021f6d5e1f1f7b1681` |

Both baseline files matched the pinned pre-edit workspace revision
`3db000fe`, and their bytes matched the retained exact production candidate.
The complete prepared tree was reconstructed from the independently recorded
production tree plus its three verified release layers, then these two changes.
Every retained backend/shared file was checked against that reconstructed
baseline before applying the approved changes.

This document and agent memory are **not** part of that narrow AWS release.
Do not publish the entire task/workspace HEAD.

## Verification already completed

The exact private release candidate passed **282 tests**, not merely the
workspace version. Test modules:

- `tests/test_assistant_short_prompt_table.py`
- `tests/test_assistant_short_course_requests.py`
- `tests/test_assistant_short_delivery_requests.py`
- `tests/test_assistant_missing_location_scope.py`
- `tests/test_assistant_existing_field_repair.py`

The suite covers the exact reported spelling:
“there is error english requirment score review all and fix it”,
the subsequent “all courses” answer after the mistaken English-award choices,
automatic pending-action preparation, source-access failures, and preservation
of read-only, exclusion, explicit-source, and named-award boundaries.

Local preparation receipts (ignored operational files, not durable application
entrypoints):

- `.local/english-routing-remote-readonly.json`
- `.local/english-routing-payload.json`
- `.local/english-routing-candidate/`
- `.local/english-routing-frozen-tests.log`
- `.local/prepare-english-routing-candidate.py`

If any receipt is unavailable, reconstruct it and revalidate its contents;
do not infer publication or live verification from this document.

## Remaining work after merge

1. Read the current production checkout, runtime revisions, sanitized origin,
   remote branch, and current operator settings using the dedicated approved
   production identity. Stop on any predecessor mismatch; the recorded branch
   observation alone does not prove what is currently running.
2. Freeze only the two approved files onto the verified predecessor, compare the
   complete tree, and rerun affected tests if any source or dependency differs.
   Publish through a fenced non-force branch operation only from a context
   authorized to deploy.
3. Use the existing guarded release transaction. Retain its fresh signed
   rehearsal-proof requirement, idle/consumer fences, rollback behavior,
   operator-recipe preservation, managed environment overlays, health checks,
   frontend identity checks, and exact API/worker runtime-revision checks.
   Do not renew billable rehearsal resources without the required fresh approval.
4. In the accepted running revision, verify both the exact original prompt and
   the immediate “all courses” follow-up resolve to `fix_fields` with only
   `english_requirements`, not English degree-title choices or catalogue actions.
   Verify English requirements expand into the existing English-test score and
   acceptance fields, without expanding into fees, locations, or other fields.
5. Take a read-only before snapshot of the exact current pending ARU review:
   university `93`, review `job_25a226c322d7`. Preserve all non-English fields,
   every unselected row, published course/English child records, review statuses,
   row versions, and existing selected-evidence identities. The review previously
   contained 337 pending rows, but select and fence the current actual cohort.
6. Use the legitimate signed-in Scrape Assistant for that review. Submit the
   approved original prompt **once**, record the submission intent and returned
   turn/job identifiers, and observe the existing job after timeouts rather than
   creating a duplicate. Do not write course data directly or bypass email OTP.
7. Assert the action and worker cohort exactly equal the snapshotted pending IDs.
   Only the selected English-score/acceptance fields may change. Preserve
   unsupported or conflicting existing scores; do not copy one course's values
   across the university.
8. Verify actual saved before/after values and selected official source evidence
   for every reported correction, including individual English components.
   Distinguish value updates, evidence-only refreshes, unchanged/unresolved rows,
   and failures. Reconcile the complete cohort, not just a few examples.
9. Reload the signed-in review and compare displayed results to stored values.
   Confirm unrelated fields, already populated campus data, published courses,
   and pending statuses remain unchanged. Report unresolved results honestly.

The preparation task may be closed under the user's reduced scope only after
its completion checks permit closure. Do not describe the AWS release or live
repair as complete until these remaining live steps have actually succeeded;
report any blocking prerequisite instead.
