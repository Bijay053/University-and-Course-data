# Worcester Scrape Assistant recovery: implementation and verification

## Status

The original discovery/filter collapse was repaired through the **signed-in
production Scrape Assistant**, using Worcester's published catalogue directly.
Its automatic, guarded verification checked 50 courses and staged 38 pending
records. Twelve candidates were skipped and no course was approved or published.

The result is **partial recovery requiring review**, not verified complete
catalogue coverage or fully accurate course data. Eleven critical quality issues
remain. The shared recognition hardening is implemented and tested locally but
has **not been deployed**. This background workspace did not deploy production;
the source-specific provider repair worked on the existing release.

## Findings from current official sources

Checked on 23 November 2026 using bounded official requests, with robots policy
checked before retrieval. No university access restrictions were bypassed.

- The failed historical run discovered 203 links and retained zero extraction
  candidates. Its generated allow rule targeted the old `www.worc.ac.uk`
  hostname and a year-stamped path, not the current course routes.
- The latest saved production repair checked the sitemap and homepage, not
  course detail pages. Its missing-main/article error concerned the sitemap.
- The sitemap starts with a decoded UTF-8 BOM. The HTML/XML dispatcher failed
  to recognize it as XML. Its 1,559 locations also use the legacy hostname;
  recognizing the XML does **not** authorize those locations.
- The rejected configured sitemap occupied one of three source slots despite
  never being fetched. This prevented following the current site's own
  catalogue navigation.
- The current homepage links to the extensionless A–Z route. The publisher
  redirects it to
  `https://www.worcester.ac.uk/study/find-a-course/a-z-of-courses.aspx`.
  The latter exposes 228 course links. That is not a count of eligible degrees.
- Current Business and Finance BA (Hons) and Accounting and Finance BA (Hons)
  pages were independently retrieved and recognized as course pages. There was
  no justification to weaken course-owned-region or eligibility checks.

## Changes and checks

1. Ignore a leading BOM only when choosing the XML inspector. Feed the
   **unchanged** document into its bounded, entity-rejecting validator.
2. Exclude unapproved source hosts before allocating the three catalogue
   source slots. Do not increase the slot count or authorize the old host.
3. Add 13 regression cases covering BOM documents, indices, missing XML
   declarations, malformed/entity XML, partial samples, original byte limits,
   HTML negatives, fresh acquisition, rejected hosts and source limits.

Targeted suite: **152 passed**, with one pre-existing Pydantic deprecation
warning. The API started successfully and the public portal rendered in the
development preview. The signed-in UI was not verified.

The initial full regression attempt stopped because Redis commands were not
on the validation PATH. Redis has now been installed as a declared managed
system dependency. Both commands are available, and the configured
`cd backend-py && scripts/run_full_scraper_regression.sh` check finished with
exit code 1: **9,503 passed, 100 failed, 106 skipped and 30 deselected**.
Because its first phase failed, the script did not reach the additional
function-scoped catalogue-review phase. This is not a passing release gate.
No recovery worker was started and no background recovery was attempted locally.

Baseline triage reproduced **all 100 full-suite failure identities** against
the pre-Worcester application snapshot. The second group used the exported
pre-fix tests and scripts as well, including spawned-process tests. No unrelated
provider logic or safety assertions were changed to make the suite green.
This establishes existing failures, not a passing full-suite gate.
The comparison is retained in `.local/worcester-full-regression-result.json`.

A subsequent read-only production check found both API and Celery running
revision `bb1e42abb28be296ba58180787b664f58c8b0875`. Inspection confirmed that
this revision still contains both old recognition/source-slot implementations.
It does not include this task's fixes. No production files or services were
changed by that check.

The before-inventory was repeated immediately before the production request:
zero Worcester rows in both `courses` and `scraped_courses`. Post-run checks
found 38 rows, all `pending`, all with null `course_id`, all belonging to the
isolated verification run. The published `courses` count and fingerprint
remained unchanged at zero. There were no pre-existing pending rows to replace.
The original failed run still retains its historical 203-to-zero diagnostics.

An earlier completion attempt was rejected before live acceptance had run;
the review found no blocking implementation defect. The production procedure
and its limitations are now recorded below rather than treating offline replay
as a live result.

Replay of the retained official responses now follows the three permitted
sources, resolves the publisher's catalogue redirect, and returns **200
candidate URLs**, the repair's existing cap. This is an offline deterministic
replay, not a production acceptance run or proof of full coverage.

## Production verification performed

1. Completed normal browser sign-in with the user's fresh mandatory email OTP.
   No OTP-store access, session fabrication or authentication bypass was used.
2. Captured the read-only before-inventory and selected the original failed
   review `job_dec38caebac0`.
3. Submitted exactly one scoped prompt, supplying the published A–Z URL and
   requiring automatic guarded verification, preserved eligibility/access checks,
   pending-only recovery and no approval/publication.
4. Confirmed automatic execution; no Run/action/approval button was clicked.
   Turn: `7c368aeb8be142d5982aeb62432a2bf2`.
   Action: `4a26d5d78efa6ef4f4efa70b2a1ce163`.
   Verification job: `job_air_6208556db63e66910f90f4c3`.
5. Waited for the existing action to finish, inspected its rendered production
   result, and independently checked the database read-only.
6. Opened its verification review in the signed-in production portal with
   browser-side writes blocked. The UI displayed **38 course groups** and
   **38 pending entries in this review**. No approval control was used.

| Production result | Actual count |
| --- | ---: |
| Selected and processed | 50 |
| Staged, all pending | 38 |
| Skipped | 12 |
| Fetch failures / extraction errors | 0 / 0 |
| Critical quality issues | 11 |
| Approved / published | 0 / 0 |

Skip reasons: `no_international_fee=10` and
`category_landing_page_missing_degree_qua=2`. These are guard outcomes, not
proof that every excluded candidate lacks an international offering.

The 11 critical issues comprise **10 suspiciously low annual fees** and
**one postgraduate course without an English test requirement**. The assistant
also reports incomplete IELTS, intakes and degree-level fields. Its terminal
state is `needs_review`; these findings must not be represented as verified
accurate course data or automatically published.

The provider repair added a current-host course allow pattern alongside the
existing rule, selected the published A–Z source and enabled the already-supported
official-catalogue fallback. Its live filter simulation changed 0/2 to 2/2
passing verified course URLs. The existing generated `auto_config` was preserved
exactly. The only other persisted additions were `admin_config.discovery` and
the repair's empty `_prev_admin_config` bookkeeping value. No eligibility or
source-access setting was relaxed.

Production remained on `bb1e42abb28be296ba58180787b664f58c8b0875`.
There is **no new code release ID**: this was an application-controlled provider
repair on the existing release, not deployment of the local shared hardening.
Any later code release must use the main project's guarded process.

Evidence: `.local/worcester-completion-safety-proof.json`,
`.local/worcester-completion-verified-result.json`,
`.local/worcester-completion-provider-changes.json` and
`.local/worcester-completion-official-catalogue-final.png`.

## Why a code release was not needed for this provider recovery

A repeat read-only inspection still found production on `bb1e42ab`, without
the two shared fixes. Rather than deploy from the background workspace,
tested the existing acquisition path with the published A–Z URL supplied
explicitly. An offline replay using the pre-fix application snapshot returned
200 candidates from that source alone, without requesting the old sitemap.
The receipt is `.local/worcester-explicit-source-baseline-replay.json`.

Both pre-fix module hashes matched production's modules. The subsequent live
run confirmed that the explicit, publisher-provided catalogue can support a
guarded provider-settings repair without deploying from this fork. This
alternative does not make the shared fixes deployed, the full regression
suite passing, the remaining quality issues resolved, or the whole catalogue
verified.

## Completion-check outcome

The subsequent completion code review and seven focused configured checks
passed. The mandatory full regression check did not:
`cd backend-py && scripts/run_full_scraper_regression.sh` exited 1 with
**101 failed, 9,611 passed, 106 skipped and 30 deselected**.

Its failures include all 100 identities previously reproduced on the pre-fix
snapshot, plus
`test_previous_parser_cache_is_refreshed_without_refetching`
(`tests/test_official_source_redirects.py`), which failed with an empty refreshed
facts list. The additional failure has not been attributed; do not label all
101 as proven pre-existing or weaken the assertion to hide it.

The task was **not marked complete** at that point. The user subsequently
authorized the broader regression repairs. No additional live assistant
request, course approval or publication was performed to work around the check.

### Authorized broader repairs

Two shared application defects were corrected locally:

- Reading saved values no longer raises a missing-key error for records without
  a source URL. Name/ID scoping still works, while an unmatched URL still selects
  nothing; the explicit preservation clause continues excluding protected rows.
- Retained-source IELTS approval now supplies the current HTML applicability
  version to the existing writer. The original course-identity, exact five-score
  preview, snapshot identity, row-version, permission, audit and read-back
  checks remain in place. A changed snapshot is still rejected without writes.

The other failures were repaired in test setup and assertions, not by relaxing
production extraction, eligibility, source-access or approval rules. In
particular, the fixtures now distinguish missing documents from origin-wide
robots failures, supply valid attachment metadata and approval storage, seed
known course titles when isolating field parsers, and verify committed process
ownership rather than relying on model-generated wording. Source-cache refresh
uses actual contiguous text and preserved quotation IDs, not reconstructed
historical full-text fragments. Shared research fixtures now reject unintended
live document-model calls.

The complete affected-file run passed 583 tests with one remaining stale
online-exclusion assertion. After correcting that test to exercise the actual
permission-checked reader, the final case passed independently: a stored Online
label with unreadable course evidence remains pending, with `needs_review`,
and does not trigger an unrelated import or a deletion. This covers all 584
tests in those affected files. The mandatory full completion checks remain the
final release gate; these focused results do not substitute for that gate.

These broader code changes have **not been deployed from this fork**. The
production Worcester result remains 38 pending rows from 50 checks, with its
quality warnings disclosed above.

### Completion-review scope correction

The fresh completion review identified a separate saved-location selector
defect: a course referenced only in “leave unchanged” could become a positive
target. The pending full run was deliberately stopped (exit 143), not counted
as a pass, so that the scope correction could be included in a fresh gate.

The location helper now separates positive selectors from preservation clauses
and applies the common protected-course policy only as a narrowing filter.
Unknown positive row IDs or course names still select nothing. URL references
ignore course-page fragments consistently. Twelve focused selector cases cover
numbered, named and URL protections, review-wide requests, conflicting
instructions, and unmatched selectors. Three database-backed automatic
execution cases give both courses valid source evidence and prove that only
the selected course changes: the protected course's version remains identical,
both records stay pending, one audit is written, no course is published and no
new scrape job is created.
