// @vitest-environment jsdom

import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Link, Router as WouterRouter } from "wouter";
import { aroundCourseEditNavigation } from "@/lib/course-edit-navigation-guard";

const reviewerTest = vi.hoisted(() => ({ id: 101 }));
vi.mock("@/context/auth", () => ({
  useAuth: () => ({ user: { id: reviewerTest.id } }),
}));

import {
  annualFeeEquivalentForDisplay,
  durationReportPrefill,
  formatRecoveryDiagnosticMessage,
  getFixResultHeading,
  SmartFixDetails,
  smartFixReportPrefill,
  isRequestedFixField,
  normalizeRequirementStatus,
  requirementRepairFields,
  ScrapingForTest,
  type ScrapingInitialReviewState,
  visibleScrapeStatus,
} from "./scraping";

describe("saved English corrections in legacy no-progress jobs", () => {
  const corrected = {
    id: 1, ok: true, attempted: true, outcome: "no_progress" as const,
    reason_code: "requested_values_updated", updated_fields: ["pte_overall", "toefl_overall"],
  };
  it("reports partial progress instead of no progress when requested PTE/TOEFL values were saved", () => {
    expect(getFixResultHeading({
      total: 337, updated: 0, skipped: 0, errors: 0,
      requestedFields: ["pte_overall", "toefl_overall"],
      courseResults: [corrected, { id: 2, ok: true, outcome: "no_progress" }],
    })).toBe("Partially successful");
  });
  it("labels corrections without claiming full verification when every row changed", () => {
    expect(getFixResultHeading({
      total: 1, updated: 0, skipped: 0, errors: 0,
      requestedFields: ["pte_overall"], courseResults: [corrected],
    })).toBe("Field values corrected");
  });
  it("keeps unverified IELTS and unrelated corrections from being labelled successful", () => {
    expect(getFixResultHeading({
      total: 1, updated: 0, skipped: 0, errors: 0,
      requestedFields: ["ielts_overall"], courseResults: [corrected],
    })).toBe("No progress");
  });
});

describe("annualFeeEquivalentForDisplay", () => {
  it("does not display an unknown fee period as yearly", () => {
    const review = initialReview();
    review.courses = [{ ...review.courses[0], internationalFee: 18720, feeTerm: null }] as ScrapingInitialReviewState["courses"];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));
    render(<ScrapingForTest initialReviewState={review} />);
    expect(screen.getByText("· period not stated")).toBeTruthy();
  });
  it("does not annualize full-course fees shorter than 12 months", () => {
    expect(annualFeeEquivalentForDisplay(48_300, 8, "Month")).toBeNull();
    expect(annualFeeEquivalentForDisplay(24_000, 51, "Week")).toBeNull();
  });

  it("annualizes full-course fees lasting at least one year", () => {
    expect(annualFeeEquivalentForDisplay(48_000, 12, "Month")).toBe(48_000);
    expect(annualFeeEquivalentForDisplay(96_000, 2, "Year")).toBe(48_000);
  });
});

describe("verified unpublished duration review", () => {
  it("renders the official citation without inventing a duration and keeps new-source reporting available", async () => {
    const review = initialReview();
    review.courses = [{
      ...review.courses[0],
      duration: null,
      durationTerm: null,
      completeness: 72,
      durationReviewStatus: {
        status: "confirmed_unpublished",
        reason: "The verified course page does not publish a duration.",
        sources: [{ url: "https://example.test/courses/1", snippet: "Study options and fees; no duration listed." }],
      },
    }] as ScrapingInitialReviewState["courses"];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));
    render(<ScrapingForTest initialReviewState={review} />);
    const status = screen.getByTestId("status-duration-unpublished-1");
    expect(status.textContent).toContain("Not published");
    expect(status.textContent).toContain("no duration listed");
    expect(status.textContent).not.toMatch(/\b\d+\s+(year|month|week)/i);
    expect((screen.getByTestId("link-duration-source-1-0") as HTMLAnchorElement).href)
      .toBe("https://example.test/courses/1");
    await userEvent.setup().click(screen.getByTestId("button-report-duration-1"));
    expect(screen.getByTestId("input-report-urls")).toBeTruthy();
    expect((screen.getByTestId("checkbox-report-duration") as HTMLInputElement).checked).toBe(true);
    expect((screen.getByTestId("input-report-description") as HTMLTextAreaElement).value)
      .toContain("recheck the unpublished duration");
  });

  it("prefills a manual recheck with the official URL rather than a numeric duration", () => {
    expect(durationReportPrefill({ courseName: "Biology", courseWebsite: "https://example.test/biology" })).toEqual({
      courseName: "Biology",
      courseUrl: "https://example.test/biology",
      fields: ["duration"],
      description: "New official evidence for Biology: please recheck the unpublished duration against the supplied course URL.",
    });
  });

  it("suppresses an obsolete automatic duration fix after source verification", async () => {
    const review = initialReview();
    review.courses = [{
      ...review.courses[0], duration: null,
      durationReviewStatus: {
        status: "confirmed_unpublished", reason: "No duration on the official page.",
        sources: [{ url: "https://example.test/courses/1", snippet: "Course overview" }],
      },
    }] as ScrapingInitialReviewState["courses"];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/scrape/staged/analyze") return jsonResponse({
        total: 1, courses_with_url: 1,
        issues: [{ field: "duration", label: "Duration", missing: 1, total: 1, current_pct: 0, expected_fill_pct: 70 }],
      });
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    const checkbox = screen.getByTestId("checkbox-logical-course-1") as HTMLInputElement;
    if (!checkbox.checked) await userEvent.setup().click(checkbox);
    await userEvent.setup().click(screen.getByRole("button", { name: "Smart Fix (1)" }));
    await waitFor(() => expect(screen.getByTestId("text-duration-unpublished-fix")).toBeTruthy());
    expect(screen.getByText(/No additional legacy-field gaps were detected/)).toBeTruthy();
    expect((screen.getByRole("button", { name: /Confirm Smart Fix/ }) as HTMLButtonElement).disabled).toBe(true);
    expect(fetchMock.mock.calls.some(([url]) => String(url) === "/api/scrape/staged/fix-jobs")).toBe(false);
  });
});

describe("Smart Fix results contract", () => {
  it("recognizes saved forced intake corrections even with zero missing issues resolved", () => {
    const courseResults = Array.from({ length: 40 }, (_, id) => ({
      id, ok: true, attempted: true, outcome: "no_progress" as const,
      updated_fields: ["intake_months"], resolved_fields: [],
    }));
    const result = {
      smart: true, total: 182, updated: 0, skipped: 0, errors: 5,
      requestedFields: ["intake_months"], beforeIssues: [], afterIssues: [],
      afterAnalysisComplete: true, courseResults,
    };
    expect(getFixResultHeading(result)).toBe("Partially successful");
    expect(getFixResultHeading({ ...result, errors: 0 })).toBe("Field values corrected");
    expect(getFixResultHeading({ ...result, afterAnalysisComplete: false })).toBe("Resolution not verified");
  });
  const issue = { field: "international_fee", label: "Fee", missing: 1, total: 1, current_pct: 0, expected_fill_pct: 0 };
  const base = {
    smart: true, total: 1, updated: 1, skipped: 0, errors: 0,
    requestedFields: ["international_fee", "duration"],
    afterAnalysisComplete: true, afterIssues: [],
    courseResults: [{ id: 1, ok: true, outcome: "completed" as const, attempted: true, resolved_fields: ["duration"], unresolved_fields: ["international_fee"] }],
  };
  it("uses fresh issue analysis for partial, full, unchanged and failed results", () => {
    expect(getFixResultHeading({ ...base, afterIssues: [issue] })).toBe("Partially successful");
    expect(getFixResultHeading(base)).toBe("Successful");
    expect(getFixResultHeading({ ...base, beforeIssues: [issue], afterIssues: [issue] })).toBe("No progress");
    expect(getFixResultHeading({ ...base, updated: 0, errors: 1, courseResults: [] })).toBe("Failed");
    expect(getFixResultHeading({ ...base, afterAnalysisComplete: false })).toBe("Resolution not verified");
    expect(getFixResultHeading({ ...base, courseResults: [{ ...base.courseResults[0], unsupported_fields: ["score_type"] }] })).toBe("Partially successful");
  });
  it("does not count verified unpublished duration as a numeric gap or a successful repair", () => {
    const reviewed = { field: "duration", label: "Duration", missing: 1, confirmed_unpublished: 1,
      total: 1, current_pct: 0, expected_fill_pct: 0 };
    const result = { ...base, beforeIssues: [reviewed], afterIssues: [reviewed],
      requestedFields: ["duration"], updated: 0, courseResults: [] };
    expect(getFixResultHeading(result)).toBe("No progress");
    render(<SmartFixDetails result={result} />);
    expect(screen.getByText("0 selected issues remaining in fresh analysis")).toBeTruthy();
  });
  it("does not treat newly confirmed nonpublication as numeric repair progress", () => {
    const missing = { field: "duration", label: "Duration", missing: 1, total: 1,
      current_pct: 0, expected_fill_pct: 50 };
    const verified = { ...missing, confirmed_unpublished: 1 };
    const result = { ...base, beforeIssues: [missing], afterIssues: [verified],
      requestedFields: ["duration"], updated: 0, courseResults: [{
        id: 1, ok: true, attempted: true, outcome: "no_progress" as const,
        made_progress: false, resolved_fields: [], unresolved_fields: ["duration"],
      }] };
    expect(getFixResultHeading(result)).toBe("No progress");
    expect(getFixResultHeading({ ...result, beforeIssues: [], courseResults: [] })).toBe("No progress");
  });
  it("groups explicit reasons, separates unattempted work, and only offers the indicated report action", async () => {
    const onReport = vi.fn();
    const row = { ...base.courseResults[0], outcome: "no_progress" as const, reason_code: "unresolved_after_official_recovery", next_action: "report_official_url", target_fields: ["duration", "international_fee"] };
    render(<SmartFixDetails result={{
      ...base, afterIssues: [issue], attempted: 2, notAttempted: 1,
      courseResults: [
        row,
        { ...row, id: 2, next_action: undefined },
        { id: 3, ok: true, outcome: "skipped", attempted: false, reason_code: "unsupported_targets", unsupported_fields: ["score_type"] },
      ],
    }} onReport={onReport} />);
    expect(screen.getByText("Attempted — unchanged: Selected issues remain after official-source recovery (2)")).toBeTruthy();
    expect(screen.getByText("Not attempted: Selected fields have no supported automatic check (1)")).toBeTruthy();
    expect(screen.getByText("1 selected issues remaining in fresh analysis")).toBeTruthy();
    const user = userEvent.setup();
    await user.click(screen.getByText("Attempted — unchanged: Selected issues remain after official-source recovery (2)"));
    expect(screen.getAllByRole("button", { name: "Report official URL" })).toHaveLength(1);
    await user.click(screen.getByRole("button", { name: "Report official URL" }));
    expect(onReport).toHaveBeenCalledWith(row);
    expect(smartFixReportPrefill(row, { courseName: "Science", courseWebsite: "https://uni.test/science" })).toEqual({
      courseName: "Science", courseUrl: "https://uni.test/science", fields: ["other"],
      description: "Smart Fix: Science. Please verify these unresolved fields using the exact official source: International Fee.",
    });
  });
  it("renders sparse smart results without inventing a next action", () => {
    render(<SmartFixDetails result={{ ...base, courseResults: [{ id: 4, ok: false, outcome: "failed" }] }} onReport={vi.fn()} />);
    expect(screen.getByText("Failed: No detailed reason supplied (1)")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Report official URL" })).toBeNull();
  });
  it.each(["initial_analysis_failed", "post_analysis_failed", "course_changed_during_fix"])("does not count saved values as resolution after %s", async (reason_code) => {
    const row = { id: 9, ok: false, outcome: "failed" as const, reason_code,
      resolved_fields: [], updated_fields: ["international_fee"], attempted: true };
    const result = { ...base, errors: 1, updated: 0, courseResults: [row] };
    expect(getFixResultHeading(result)).toBe("Resolution not verified");
    render(<SmartFixDetails result={result} />);
    await userEvent.setup().click(screen.getByText(/Failed: .*resolution unverified; recheck/));
    expect(screen.getByText("Resolved: Not verified — recheck this course")).toBeTruthy();
    expect(screen.getByText("Saved value changes (not verified as issue resolution): International Fee")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Report official URL" })).toBeNull();
  });
});

describe("visibleScrapeStatus", () => {
  it("shows completed lifecycle jobs with errors as a warning", () => {
    expect(visibleScrapeStatus("completed", 82)).toBe("completed_with_errors");
  });

  it("keeps clean lifecycle completion successful", () => {
    expect(visibleScrapeStatus("completed", 0)).toBe("completed");
  });
});

describe("formatRecoveryDiagnosticMessage", () => {
  it("uses backend operator labels for required recovery facts", () => {
    expect(formatRecoveryDiagnosticMessage({
      message: "AI extraction finished.",
      missing_required_fields: ["international_fee", "english_score"],
      missing_required_field_labels: ["International Fee", "English Requirements"],
    })).toBe(
      "AI extraction finished. Missing required facts: International Fee, English Requirements.",
    );
  });

  it("keeps future required facts readable when labels are absent", () => {
    expect(formatRecoveryDiagnosticMessage({
      message: "AI extraction finished.",
      missing_required_fields: ["professional_accreditation"],
    })).toBe(
      "AI extraction finished. Missing required facts: Professional Accreditation.",
    );
  });

  it("does not duplicate readable facts already present in the log message", () => {
    expect(formatRecoveryDiagnosticMessage({
      message: "AI extraction finished. Missing required facts: Duration.",
      missing_required_fields: ["duration"],
      missing_required_field_labels: ["Duration"],
    })).toBe("AI extraction finished. Missing required facts: Duration.");
  });
});

vi.mock("@workspace/api-client-react", () => ({
  useListUniversities: () => ({
    data: { data: [{ id: 7, name: "Batch University", country: "AU", city: "Sydney" }] },
  }),
  getListApplicationReviewQueryKey: (params: unknown) => ["application-review", params],
  useListApplicationReview: () => ({
    data: { held: 0, excluded: 0, total: 0, reasonCounts: {}, rows: [], verificationComplete: true },
    isLoading: false,
    isFetching: false,
    isError: false,
    refetch: vi.fn(),
  }),
  useRecheckApplication: () => ({ mutate: vi.fn(), isPending: false }),
  useConfirmApplication: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("@/hooks/use-toast", () => ({
  useToast: () => ({ toast: vi.fn() }),
}));

vi.mock("@/components/can", () => ({
  Can: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useCan: () => ({ can: () => true, canAny: () => true }),
}));

vi.mock("@/components/scrape-job-card", () => ({
  ScrapeJobCard: () => null,
}));

const feeCardTestControls = vi.hoisted(() => ({ showSave: false }));
vi.mock("@/components/published-fee-variants", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/published-fee-variants")>();
  return {
    ...actual,
    PublishedFeeVariants: (props: React.ComponentProps<typeof actual.PublishedFeeVariants>) => (
      <>
        <actual.PublishedFeeVariants {...props} />
        {feeCardTestControls.showSave && (
          <button type="button" onClick={() => {
            // A server response still contains the old values for unrelated fields.
            const saved = {
              ...props.course, id: Number(props.id), courseName: "Course 1", description: "Old description",
              internationalFee: 19050, currency: "GBP", feeTerm: "Annual", feeYear: 2027,
              feeSelection: { snapshotToken: "new-token", options: [], selectedOptionId: "new-option" },
            };
            props.onCourseUpdated?.(saved);
          }}>Simulate saved fee</button>
        )}
      </>
    ),
  };
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
  localStorage.clear();
  reviewerTest.id = 101;
  feeCardTestControls.showSave = false;
});

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

it("opens history using summaries and hydrates evidence only when Sources expands", async () => {
  const jobId = "history-summary-job";
  const row = { id: 43, universityId: 7, scrapeJobId: jobId,
    courseName: "History Summary Course", status: "pending",
    evidenceLoaded: false, evidenceCount: 1 };
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.startsWith("/api/scrape/history?")) return jsonResponse({
      runs: [{ runtimeJobId: jobId, universityId: 7, universityName: "Batch University",
        status: "completed", stagedCount: 1, releaseHistory: [], releaseWarnings: [] }],
      total: 1,
    });
    if (url === `/api/scrape/history/${jobId}?view=summary`) return jsonResponse({
      logs: [], stagedCourses: [row], unresolvedCourses: [],
    });
    if (url === `/api/scrape/staged/43/evidence?jobId=${jobId}&universityId=7`)
      return jsonResponse({ course: { ...row, evidence: [{
        id: 11, fieldKey: "course_name", candidateValue: "History Summary Course",
        sourceUrl: null, pageType: "course", extractionMethod: "html",
        snippet: "Historic source", confidence: 0.9, selected: true,
      }] } });
    if (url === "/api/import/history") return jsonResponse([]);
    if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<ScrapingForTest initialReviewState={{ universityId: 7, jobId: "empty-review", courses: [] }} />);
  await userEvent.setup().click(await screen.findByRole("button", { name: "View Courses" }));
  expect(await screen.findByText("History Summary Course")).toBeTruthy();
  expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/staged/43/evidence?"))).toBe(false);
  expect(fetchMock.mock.calls.some(([input]) => String(input) === `/api/scrape/history/${jobId}`)).toBe(false);
  expect(fetchMock.mock.calls.some(([input]) => String(input) === `/api/scrape/history/${jobId}?view=summary`)).toBe(true);
  await userEvent.setup().click(screen.getByTestId("sources-toggle-43"));
  expect(await screen.findByText(/Historic source/)).toBeTruthy();
});

function initialReview(): ScrapingInitialReviewState {
  return {
    universityId: 7,
    jobId: "repair-job",
    courses: Array.from({ length: 51 }, (_, index) => ({
      id: index + 1,
      scrapeJobId: "repair-job",
      universityId: 7,
      courseName: `Course ${index + 1}`,
      courseWebsite: `https://example.test/courses/${index + 1}`,
      status: "pending",
      intakeMonths: [],
      scrapeWarnings: [],
      createdAt: "2026-09-03T00:00:00Z",
    })) as unknown as ScrapingInitialReviewState["courses"],
  };
}

describe("quality-blocked pending review visibility", { timeout: 20_000 }, () => {
  it("refreshes current counts after consolidation while keeping original totals explicitly historical", async () => {
    const review = initialReview();
    review.courses = Array.from({ length: 182 }, (_, index) => ({
      ...review.courses[0], id: index + 1, courseName: `Course ${index + 1}`,
      courseWebsite: `https://example.test/courses/${index + 1}`,
    }));
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({
        courses: review.courses.slice(0, 149),
        lastScrape: { jobId: "repair-job", staged: 182, totalFound: 199,
          durationMs: 1081000, skipped: 17, errors: 0 },
      });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));
    render(<ScrapingForTest initialReviewState={review} />);
    await userEvent.setup().click(screen.getByTitle("Reload staged courses and refresh quality scores"));
    await waitFor(() => expect(screen.getByTestId("text-review-entry-count").textContent).toContain("149 pending"));
    expect(screen.getByTestId("current-review-summary").textContent).toContain("33 fewer");
    expect(screen.getByTestId("original-scrape-history").hasAttribute("open")).toBe(false);
    expect(screen.getByText(/182 review entries staged in/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Approve (149 courses)" })).toBeTruthy();
  });

  function mockReview(courses: ScrapingInitialReviewState["courses"]) {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));
  }

  it("shows all 182 entries and flags the 119 needing fixes without changing their state", () => {
    const review = initialReview();
    review.courses = Array.from({ length: 182 }, (_, index) => ({
      ...review.courses[0],
      id: index + 1,
      courseName: `Course ${index + 1}`,
      courseWebsite: `https://example.test/courses/${index + 1}`,
      autoPublishStatus: index < 119 ? "data_quality_failure" : "review",
    }));
    mockReview(review.courses);
    render(<ScrapingForTest initialReviewState={review} />);
    expect(screen.getByTestId("text-review-entry-count").textContent).toContain("182 pending entries");
    expect(screen.getByTestId("text-review-logical-course-count").textContent).toContain("182 course groups");
    expect(screen.getByTestId("text-review-quality-blocked-count").textContent).toContain("119 need data-quality fixes");
    expect(screen.getByTestId("text-review-quality-warning").textContent).toContain("Approval and publication checks still apply");
    expect(screen.getAllByTestId(/^row-logical-course-/)).toHaveLength(182);
    expect(screen.getAllByText("⛔ Data Quality Failure")).toHaveLength(119);
    expect(review.courses.every(course => course.status === "pending")).toBe(true);
  });

  it("does not show a quality-failure warning when no rows have that decision", () => {
    const review = initialReview();
    review.courses = [review.courses[0]];
    mockReview(review.courses);
    render(<ScrapingForTest initialReviewState={review} />);
    expect(screen.queryByTestId("text-review-quality-blocked-count")).toBeNull();
    expect(screen.queryByTestId("text-review-quality-warning")).toBeNull();
  });

  it("flags a campus group even when only its non-representative member needs fixes", () => {
    const review = initialReview();
    review.courses = [1, 2].map(id => ({
      ...review.courses[0], id, courseName: "Shared course", degreeLevel: "Master",
      courseWebsite: "https://example.test/shared",
      courseLocation: id === 1 ? "Manchester" : "Birmingham",
      autoPublishStatus: id === 1 ? "review" : "data_quality_failure",
      extraction_method: {
        campus_fee_scope: { split_from_id: 10, original_name: "Shared course" },
        fee_variants: { selected: [{ study_variant: "Standard" }] },
      },
    })) as ScrapingInitialReviewState["courses"];
    mockReview(review.courses);
    render(<ScrapingForTest initialReviewState={review} />);
    expect(screen.getByTestId("text-review-entry-count").textContent).toContain("2 pending entries");
    expect(screen.getByTestId("text-review-logical-course-count").textContent).toContain("1 course groups");
    expect(within(screen.getByTestId("row-logical-course-1")).getByText("⛔ Data Quality Failure")).toBeTruthy();
  });
});

// These full-page tests perform multiple editor/report transitions. Keep a
// bounded allowance for JSDOM layout work while backend tests share the CPU.
describe("unfinished course recovery report navigation", { timeout: 15_000 }, () => {
  it("guards history paging and filtering before removing a changed report", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith("/api/scrape/history?")) return jsonResponse({
        runs: url.includes("offset=10") ? [{
          runtimeJobId: "second-job", universityId: 7, universityName: "Another University",
          status: "completed", releaseHistory: [], releaseWarnings: [],
        }] : [{
          runtimeJobId: "first-job", universityId: 7, universityName: "Test University",
          status: "completed", releaseHistory: [], releaseWarnings: [],
        }],
        total: 20,
      });
      if (url.endsWith("/course-reports")) return jsonResponse({ reports: [], source_exclusions: {} });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));
    render(<ScrapingForTest initialReviewState={initialReview()} />);
    const historyRow = await screen.findByText("Test University");
    const report = within(historyRow.closest("#scrape-history-first-job") as HTMLElement);
    fireEvent.click(report.getByTestId("button-report-courses"));
    fireEvent.change(report.getByTestId("input-report-description"), { target: { value: "Unfinished report" } });
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(false).mockReturnValueOnce(true);
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText("Page 1 / 2")).toBeTruthy();
    expect(report.getByTestId("input-report-description")).toHaveProperty("value", "Unfinished report");
    fireEvent.change(screen.getByPlaceholderText("e.g. abc123def456"), { target: { value: "release" } });
    expect(screen.getByPlaceholderText("e.g. abc123def456")).toHaveProperty("value", "");
    expect(confirm).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByText("Another University")).toBeTruthy();
    expect(screen.queryByTestId("input-report-description")).toBeNull();
    confirm.mockRestore();
  });
  it("blocks app navigation, back navigation and reload until the report is discarded", async () => {
    const review = initialReview();
    review.courses = [{
      ...review.courses[0],
      duration: null,
      durationTerm: null,
      durationReviewStatus: {
        status: "confirmed_unpublished",
        reason: "Official course page does not publish a duration.",
        sources: [{ url: "https://example.test/courses/1", snippet: "No duration listed." }],
      },
    }] as ScrapingInitialReviewState["courses"];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/course-reports")) return jsonResponse({ reports: [], source_exclusions: {} });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));
    window.history.replaceState(null, "", "/scraping");
    render(
      <WouterRouter aroundNav={aroundCourseEditNavigation}>
        <Link href="/bulk" data-testid="report-nav-away">Bulk Upload</Link>
        <ScrapingForTest initialReviewState={review} />
      </WouterRouter>,
    );
    await userEvent.setup().click(screen.getByTestId("button-report-duration-1"));
    const description = await screen.findByTestId("input-report-description");
    fireEvent.change(description, { target: { value: "My own evidence" } });
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(false).mockReturnValueOnce(true);
    fireEvent.click(screen.getByTestId("report-nav-away"));
    expect(confirm).toHaveBeenCalledWith("You have an unfinished course recovery report. Leave this page and discard it?");
    expect(window.location.pathname).toBe("/scraping");
    expect((description as HTMLTextAreaElement).value).toBe("My own evidence");
    const unload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
    window.history.replaceState(null, "", "/bulk");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(window.location.pathname).toBe("/scraping");
    expect((description as HTMLTextAreaElement).value).toBe("My own evidence");
    fireEvent.click(screen.getByTestId("button-approve-logical-course-1"));
    await waitFor(() => expect(screen.queryByTestId("row-logical-course-1")).toBeNull());
    expect((screen.getByTestId("input-report-description") as HTMLTextAreaElement).value).toBe("My own evidence");
    fireEvent.click(screen.getByTestId("report-nav-away"));
    expect(window.location.pathname).toBe("/bulk");
    confirm.mockRestore();
  });
});

describe("discarding a course edit", { timeout: 15_000 }, () => {
  function openCourseEditor({ routing = false, save = false } = {}) {
    const review = initialReview();
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/1/evidence?jobId=repair-job&universityId=7")
        return jsonResponse({ course: { ...review.courses[0], rawData: { source: "official" } } });
      if (url === "/api/scrape/staged/1" && init?.method === "PUT" && save)
        return jsonResponse({ course: { ...review.courses[0], courseName: "Draft course" } });
      if (url === "/api/scrape/staged/repair-job?view=summary")
        return jsonResponse({ courses: review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      if (init?.method === "PUT") throw new Error("Discard must not save");
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    if (routing) {
      window.history.replaceState(null, "", "/scraping");
      render(
        <WouterRouter aroundNav={aroundCourseEditNavigation}>
          <Link href="/bulk" data-testid="nav-away">Bulk Upload</Link>
          <ScrapingForTest initialReviewState={review} />
        </WouterRouter>,
      );
    } else {
      render(<ScrapingForTest initialReviewState={review} />);
    }
    return fetchMock;
  }

  async function editName() {
    await userEvent.setup().click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
    const name = await screen.findByDisplayValue("Course 1");
    fireEvent.change(name, { target: { value: "Draft course" } });
  }

  function tryLeavePage() {
    fireEvent.click(screen.getByTestId("nav-away"));
  }

  function tryUnload() {
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  }

  it("warns on in-app navigation with a changed draft and allows leaving after confirmation", async () => {
    openCourseEditor({ routing: true });
    await editName();
    const draftKey = "staged-course-draft:v1:101:repair-job:repair-job:7:1";
    await waitFor(() => expect(localStorage.getItem(draftKey)).not.toBeNull());
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    tryLeavePage();
    expect(confirm).toHaveBeenCalledWith("You have unsaved course edits. Leave this page and discard them?");
    expect(window.location.pathname).toBe("/scraping");
    expect(screen.getByDisplayValue("Draft course")).toBeTruthy();
    expect(localStorage.getItem(draftKey)).not.toBeNull();
    tryLeavePage();
    expect(window.location.pathname).toBe("/bulk");
    expect(localStorage.getItem(draftKey)).toBeNull();
  });

  it("does not warn when an untouched editor navigates to another page", async () => {
    openCourseEditor({ routing: true });
    await userEvent.setup().click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
    await screen.findByDisplayValue("Course 1");
    const confirm = vi.spyOn(window, "confirm");
    tryLeavePage();
    expect(window.location.pathname).toBe("/bulk");
    expect(confirm).not.toHaveBeenCalled();
  });

  it("warns on reload or tab close only while the draft is changed", async () => {
    openCourseEditor();
    expect(tryUnload()).toBe(false);
    await editName();
    expect(tryUnload()).toBe(true);
    fireEvent.change(screen.getByDisplayValue("Draft course"), { target: { value: "Course 1" } });
    expect(tryUnload()).toBe(false);
    fireEvent.change(screen.getByDisplayValue("Course 1"), { target: { value: "Draft course" } });
    expect(tryUnload()).toBe(true);
    await userEvent.setup().click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.setup().click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Discard changes" }));
    expect(tryUnload()).toBe(false);
  });

  it("does not block navigation after an unchanged draft or a successful save", async () => {
    openCourseEditor({ routing: true, save: true });
    const confirm = vi.spyOn(window, "confirm");
    await userEvent.setup().click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
    await screen.findByDisplayValue("Course 1");
    expect(tryUnload()).toBe(false);
    await userEvent.setup().click(screen.getByRole("button", { name: "Cancel" }));
    await editName();
    expect(tryUnload()).toBe(true);
    await userEvent.setup().click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit Scraped Course" })).toBeNull());
    expect(tryUnload()).toBe(false);
    tryLeavePage();
    expect(window.location.pathname).toBe("/bulk");
    expect(confirm).not.toHaveBeenCalled();
  });

  it("does not block navigation after explicitly discarding a draft", async () => {
    openCourseEditor({ routing: true });
    await editName();
    await userEvent.setup().click(screen.getByRole("button", { name: "Cancel" }));
    await userEvent.setup().click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Discard changes" }));
    const confirm = vi.spyOn(window, "confirm");
    tryLeavePage();
    expect(window.location.pathname).toBe("/bulk");
    expect(confirm).not.toHaveBeenCalled();
  });

  it("restores the review URL and draft when Back navigation is declined", async () => {
    openCourseEditor({ routing: true });
    await editName();
    const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    window.history.replaceState(null, "", "/bulk");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(window.location.pathname).toBe("/scraping");
    expect(screen.getByDisplayValue("Draft course")).toBeTruthy();
    window.history.replaceState(null, "", "/bulk");
    window.dispatchEvent(new PopStateEvent("popstate"));
    expect(window.location.pathname).toBe("/bulk");
    expect(confirm).toHaveBeenCalledTimes(2);
  });

  async function attemptClose(user: ReturnType<typeof userEvent.setup>, route: "cancel" | "escape" | "outside") {
    if (route === "cancel") await user.click(screen.getByRole("button", { name: "Cancel" }));
    if (route === "escape") await user.keyboard("{Escape}");
    if (route === "outside") fireEvent.pointerDown(document.body);
  }

  it.each(["cancel", "escape", "outside"] as const)(
    "warns before %s discards a changed draft, and lets reviewers keep or discard it",
    async (route) => {
      const fetchMock = openCourseEditor();
      const user = userEvent.setup();
      await user.click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
      const name = await screen.findByDisplayValue("Course 1");
      fireEvent.change(name, { target: { value: "Draft course" } });
      await attemptClose(user, route);
      const prompt = await screen.findByRole("alertdialog", { name: "Discard unsaved course edits?" });
      expect(screen.getByDisplayValue("Draft course")).toBeTruthy();
      await user.click(within(prompt).getByRole("button", { name: "Keep editing" }));
      await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
      expect(screen.getByDisplayValue("Draft course")).toBeTruthy();
      await attemptClose(user, route);
      await user.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Discard changes" }));
      await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit Scraped Course" })).toBeNull());
      expect(screen.queryByDisplayValue("Draft course")).toBeNull();
      expect(fetchMock.mock.calls.some(([url, init]) => String(url) === "/api/scrape/staged/1" && init?.method === "PUT")).toBe(false);
    },
    12000,
  );

  it.each(["cancel", "escape", "outside"] as const)("closes an unchanged draft with %s without warning", async (route) => {
    openCourseEditor();
    const user = userEvent.setup();
    await user.click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
    await screen.findByDisplayValue("Course 1");
    await attemptClose(user, route);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit Scraped Course" })).toBeNull());
    expect(screen.queryByRole("alertdialog")).toBeNull();
  });

  it("does not warn after a reviewer reverses their edits", async () => {
    openCourseEditor();
    const user = userEvent.setup();
    await user.click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
    const name = await screen.findByDisplayValue("Course 1");
    fireEvent.change(name, { target: { value: "Temporary name" } });
    fireEvent.change(name, { target: { value: "Course 1" } });
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit Scraped Course" })).toBeNull());
    expect(screen.queryByRole("alertdialog")).toBeNull();
  });

  it("detects a changed intake list but not a restored empty list", async () => {
    openCourseEditor();
    const user = userEvent.setup();
    await user.click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
    const intake = await screen.findByPlaceholderText("January, March, July");
    fireEvent.change(intake, { target: { value: "January, March" } });
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await screen.findByRole("alertdialog", { name: "Discard unsaved course edits?" });
    await user.click(screen.getByRole("button", { name: "Keep editing" }));
    fireEvent.change(intake, { target: { value: "" } });
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit Scraped Course" })).toBeNull());
    expect(screen.queryByRole("alertdialog")).toBeNull();
  }, 12000);
});

describe("interrupted course edits", () => {
  const key = "staged-course-draft:v1:101:repair-job:repair-job:7:1";
  function openReview(courseName = "Course 1", reviewJobId = "repair-job") {
    const review = initialReview();
    review.jobId = reviewJobId;
    review.courses = [{ ...review.courses[0], scrapeJobId: reviewJobId, courseName }] as typeof review.courses;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === `/api/scrape/staged/1/evidence?jobId=${reviewJobId}&universityId=7`)
        return jsonResponse({ course: { ...review.courses[0], rawData: { secret: "not a draft" } } });
      if (url === "/api/scrape/staged/1" && init?.method === "PUT")
        return jsonResponse({ course: { ...review.courses[0], courseName: "Draft course" } });
      if (url === `/api/scrape/staged/${reviewJobId}?view=summary`)
        return jsonResponse({ courses: review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const view = render(<ScrapingForTest initialReviewState={review} />);
    return { ...view, fetchMock };
  }
  async function openEditor() {
    await userEvent.setup().click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
    return screen.findByDisplayValue("Course 1");
  }
  async function makeDraft() {
    const input = await openEditor();
    fireEvent.change(input, { target: { value: "Draft course" } });
    await waitFor(() => expect(localStorage.getItem(key)).toContain("Draft course"));
  }

  it("offers an opt-in restore after a crash, without retaining raw evidence; removes it after save", async () => {
    const first = openReview();
    await makeDraft();
    const stored = localStorage.getItem(key)!;
    expect(stored).not.toContain("rawData");
    expect(stored).not.toContain("secret");
    first.unmount(); // Simulated browser interruption: no deliberate discard.
    const second = openReview();
    await openEditor();
    expect(screen.getByTestId("course-draft-recovery")).toBeTruthy();
    expect(screen.getByDisplayValue("Course 1")).toBeTruthy();
    await userEvent.setup().click(screen.getByRole("button", { name: "Restore draft" }));
    expect(screen.getByDisplayValue("Draft course")).toBeTruthy();
    await userEvent.setup().click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(localStorage.getItem(key)).toBeNull());
    expect(second.fetchMock.mock.calls.some(([url, init]) =>
      String(url) === "/api/scrape/staged/1" && init?.method === "PUT"
      && JSON.parse(String(init.body)).courseName === "Draft course")).toBe(true);
  });

  it("rejects stale course data, wrong review job, wrong reviewer and expired drafts", async () => {
    const first = openReview();
    await makeDraft();
    first.unmount();
    const second = openReview("New server value");
    await userEvent.setup().click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
    await screen.findByDisplayValue("New server value");
    expect(screen.queryByTestId("course-draft-recovery")).toBeNull();
    expect(localStorage.getItem(key)).toBeNull();
    second.unmount();

    const third = openReview();
    await makeDraft();
    third.unmount();
    reviewerTest.id = 202;
    const fourth = openReview();
    await openEditor();
    expect(screen.queryByTestId("course-draft-recovery")).toBeNull();
    fourth.unmount();
    reviewerTest.id = 101;
    const fifth = openReview("Course 1", "other-job");
    await openEditor();
    expect(screen.queryByTestId("course-draft-recovery")).toBeNull();
    fifth.unmount();

    const expired = JSON.parse(localStorage.getItem(key)!);
    expired.savedAt = Date.now() - 25 * 60 * 60 * 1000;
    localStorage.setItem(key, JSON.stringify(expired));
    openReview();
    await openEditor();
    expect(screen.queryByTestId("course-draft-recovery")).toBeNull();
    expect(localStorage.getItem(key)).toBeNull();
  });

  it("clears an offered draft on explicit discard and a changed draft when edits are reversed", async () => {
    const first = openReview();
    await makeDraft();
    first.unmount();
    const second = openReview();
    await openEditor();
    await userEvent.setup().click(screen.getByRole("button", { name: "Discard draft" }));
    expect(localStorage.getItem(key)).toBeNull();
    expect(screen.getByDisplayValue("Course 1")).toBeTruthy();
    fireEvent.change(screen.getByDisplayValue("Course 1"), { target: { value: "Temporary" } });
    await waitFor(() => expect(localStorage.getItem(key)).not.toBeNull());
    fireEvent.change(screen.getByDisplayValue("Temporary"), { target: { value: "Course 1" } });
    await waitFor(() => expect(localStorage.getItem(key)).toBeNull());
    second.unmount();
  });
});

describe("fee card updates in an open editor", () => {
  it.each([true, false])("preserves unrelated draft fields and only warns for actual unsaved edits (draft: %s)", async (hasDraft) => {
    feeCardTestControls.showSave = true;
    const review = initialReview();
    const original = {
      ...review.courses[0], description: "Old description",
      internationalFee: 17500, currency: "GBP", feeTerm: "Annual", feeYear: 2026,
      feeVariants: { status: "unresolved", selected: [], options: [] },
      feeSelection: { snapshotToken: "old-token", options: [], selectedOptionId: null },
    };
    review.courses = [original] as ScrapingInitialReviewState["courses"];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/1/evidence?jobId=repair-job&universityId=7")
        return jsonResponse({ course: { ...original, rawData: { source: "official" } } });
      if (url === "/api/scrape/staged/repair-job?view=summary")
        return jsonResponse({ courses: [{ ...original, internationalFee: 19050, feeYear: 2027,
          feeSelection: { snapshotToken: "new-token", options: [], selectedOptionId: "new-option" },
          courseName: "Course 1", courseQuality: {
            id: 1, score: 85, tier: "review", label: "Needs Review", issues: [], breakdown: {},
          } }] });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      if (init?.method === "PUT") throw new Error("Cancel must not save");
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    await user.click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
    const dialog = await screen.findByRole("dialog", { name: "Edit Scraped Course" });
    if (hasDraft) {
      fireEvent.change(within(dialog).getByDisplayValue("Course 1"), { target: { value: "Draft name" } });
      fireEvent.change(within(dialog).getByDisplayValue("Old description"), { target: { value: "Draft description" } });
    }
    await user.click(within(dialog).getByRole("button", { name: "Simulate saved fee" }));
    await waitFor(() => expect(within(dialog).getByDisplayValue("19050")).toBeTruthy());
    await waitFor(() => expect(screen.getByTestId("row-logical-course-1").textContent).toContain("85%"));
    expect(within(dialog).getByDisplayValue(hasDraft ? "Draft name" : "Course 1")).toBeTruthy();
    expect(within(dialog).getByDisplayValue(hasDraft ? "Draft description" : "Old description")).toBeTruthy();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    if (hasDraft) {
      const warning = await screen.findByRole("alertdialog", { name: "Discard unsaved course edits?" });
      await user.click(within(warning).getByRole("button", { name: "Keep editing" }));
      expect(within(dialog).getByDisplayValue("Draft name")).toBeTruthy();
      expect(within(dialog).getByDisplayValue("Draft description")).toBeTruthy();
    } else {
      await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit Scraped Course" })).toBeNull());
      expect(screen.queryByRole("alertdialog")).toBeNull();
    }
    expect(fetchMock.mock.calls.some(([url, init]) => String(url) === "/api/scrape/staged/1" && init?.method === "PUT")).toBe(false);
  });
});

describe("review quality snapshot", () => {
  it("does not replace an unsaved fee amount when a quality-only retry returns", async () => {
    const review = initialReview();
    const original = { ...review.courses[0], internationalFee: 17500, currency: "GBP", feeTerm: "Annual" };
    review.courses = [original] as ScrapingInitialReviewState["courses"];
    let finishRetry!: (response: Response) => void;
    let saveConfirmed = false;
    let qualityFailureReturned = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/1/evidence?jobId=repair-job&universityId=7")
        return jsonResponse({ course: { ...original, rawData: { source: "official" } } });
      if (url === "/api/scrape/staged/1" && init?.method === "PUT") {
        saveConfirmed = true;
        return jsonResponse({ course: original });
      }
      if (url === "/api/scrape/staged/repair-job?view=summary") {
        if (!saveConfirmed) return jsonResponse({ courses: [original] });
        if (!qualityFailureReturned) {
          qualityFailureReturned = true;
          return jsonResponse({ error: "Unavailable" }, 503);
        }
        return new Promise<Response>(resolve => { finishRetry = resolve; });
      }
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    const row = screen.getByTestId("row-logical-course-1");
    await user.click(within(row).getByTitle("Edit"));
    await screen.findByRole("dialog", { name: "Edit Scraped Course" });
    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    const unavailable = await screen.findByTestId("quality-unavailable-1");
    await user.click(within(unavailable).getByRole("button", { name: "Retry quality" }));
    await waitFor(() => expect(finishRetry).toBeDefined());
    await user.click(within(row).getByTitle("Edit"));
    const dialog = await screen.findByRole("dialog", { name: "Edit Scraped Course" });
    fireEvent.change(within(dialog).getByDisplayValue("17500"), { target: { value: "18000" } });
    finishRetry(jsonResponse({ courses: [{
      ...original, courseQuality: { id: 1, score: 85, tier: "review", label: "Needs Review",
        issues: [], breakdown: {} },
    }] }));
    await waitFor(() => expect(within(row).getByText("85%")).toBeTruthy());
    expect(within(dialog).getByDisplayValue("18000")).toBeTruthy();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(await screen.findByRole("alertdialog", { name: "Discard unsaved course edits?" })).toBeTruthy();
  }, 15000);

  it("replaces a running scrape's incomplete degree warning with the score from the displayed row", async () => {
    const review = initialReview();
    const oldQuality = {
      id: 1, score: 70, tier: "review", label: "Needs Review",
      issues: [{ code: "missing_degree_level", label: "No Degree Level", severity: "warning",
        field: "degree_level", detail: "Degree level not extracted." }],
      breakdown: { degree_level: { fill: false, quality: null, issues: ["Degree level not extracted."] } },
    };
    review.courses = [{
      ...review.courses[0], courseName: "MA Banking and Finance",
      degreeLevel: null, courseQuality: oldQuality,
    }] as unknown as ScrapingInitialReviewState["courses"];
    const fetched = [{
      ...review.courses[0], degreeLevel: "Master",
      courseQuality: { ...oldQuality, score: 80, issues: [],
        breakdown: { degree_level: { fill: true, quality: "good", issues: [] } } },
    }];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: fetched });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    const row = screen.getByTestId("row-logical-course-1");
    expect(within(row).getByText("No Degree Level")).toBeTruthy();
    await userEvent.setup().click(screen.getByTitle("Reload staged courses and refresh quality scores"));
    await waitFor(() => expect(within(row).getByText("Master")).toBeTruthy());
    expect(within(row).queryByText("No Degree Level")).toBeNull();
    expect(within(row).getByText("80%")).toBeTruthy();
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/course-quality"))).toBe(false);
  });

  it("shows an unavailable state after a saved edit cannot reload and retries the current row", async () => {
    const review = initialReview();
    const staleQuality = { id: 1, score: 90, tier: "good", label: "Good", issues: [], breakdown: {} };
    const currentQuality = { ...staleQuality, score: 80, tier: "review", label: "Needs Review" };
    review.courses = [{ ...review.courses[0], degreeLevel: "Master", courseQuality: staleQuality }] as unknown as ScrapingInitialReviewState["courses"];
    const original = review.courses[0];
    let summaryAttempts = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/1/evidence?jobId=repair-job&universityId=7")
        return jsonResponse({ course: { ...original, rawData: { source: "official" } } });
      if (url === "/api/scrape/staged/1" && init?.method === "PUT")
        return jsonResponse({ course: { ...original, courseName: "Edited course" } });
      if (url === "/api/scrape/staged/repair-job?view=summary") {
        summaryAttempts++;
        if (summaryAttempts === 1) return jsonResponse({ error: "Temporarily unavailable" }, 503);
        return jsonResponse({ courses: [{ ...original, courseName: "Edited course", courseQuality: currentQuality }] });
      }
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    const row = screen.getByTestId("row-logical-course-1");
    expect(within(row).getByText("90%")).toBeTruthy();
    await user.click(within(row).getByTitle("Edit"));
    await screen.findByDisplayValue("Course 1");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    const unavailable = await screen.findByTestId("quality-unavailable-1");
    expect(screen.queryByTestId("course-save-error")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry Save" })).toBeNull();
    expect(within(row).queryByText("90%")).toBeNull();
    expect(unavailable.textContent).toContain("Quality unavailable");
    await user.click(within(unavailable).getByRole("button", { name: "Retry quality" }));
    await waitFor(() => expect(within(row).getByText("80%")).toBeTruthy());
    expect(within(row).queryByText("90%")).toBeNull();
    expect(screen.queryByTestId("quality-unavailable-1")).toBeNull();
    expect(summaryAttempts).toBe(2);
  });

  it.each(["network", "http"])("keeps unsaved edits after a %s save failure and retries the PUT", async (failure) => {
    const review = initialReview();
    const original = review.courses[0];
    const quality = { id: 1, score: 90, tier: "good", label: "Good", issues: [], breakdown: {} };
    review.courses = [{ ...original, courseQuality: quality }] as unknown as ScrapingInitialReviewState["courses"];
    let attempts = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/1/evidence?jobId=repair-job&universityId=7")
        return jsonResponse({ course: { ...original, rawData: { source: "official" } } });
      if (url === "/api/scrape/staged/1" && init?.method === "PUT") {
        attempts++;
        expect(JSON.parse(String(init.body)).courseName).toBe("My unsaved edit");
        if (attempts === 1) {
          if (failure === "network") throw new Error("Connection lost");
          return jsonResponse({ message: "Please try again" }, 503);
        }
        return jsonResponse({ course: { ...original, courseName: "My unsaved edit" } });
      }
      if (url === "/api/scrape/staged/repair-job?view=summary")
        return jsonResponse({ courses: [{ ...original, courseName: "My unsaved edit",
          courseQuality: { ...quality, score: 100 } }] });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    const row = screen.getByTestId("row-logical-course-1");
    await user.click(within(row).getByTitle("Edit"));
    const name = await screen.findByDisplayValue("Course 1");
    await user.clear(name);
    await user.type(name, "My unsaved edit");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));

    const error = await screen.findByTestId("course-save-error");
    expect(error.textContent).toContain(failure === "http" ? "Changes not saved" : "Could not confirm save");
    expect((screen.getByDisplayValue("My unsaved edit") as HTMLInputElement).value).toBe("My unsaved edit");
    const unsavedUnload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(unsavedUnload);
    expect(unsavedUnload.defaultPrevented).toBe(true);
    expect(within(row).getByText("90%")).toBeTruthy();
    expect(screen.queryByTestId("quality-unavailable-1")).toBeNull();
    expect(fetchMock.mock.calls.filter(([url]) => String(url) === "/api/scrape/staged/repair-job?view=summary")).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "Retry Save" }));
    await waitFor(() => expect(within(row).getByText("100%")).toBeTruthy());
    expect(attempts).toBe(2);
    expect(screen.queryByTestId("course-save-error")).toBeNull();
    expect(screen.queryByDisplayValue("My unsaved edit")).toBeNull();
    const savedUnload = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(savedUnload);
    expect(savedUnload.defaultPrevented).toBe(false);
  });

  it.each([
    { nextId: 2, outcome: "success" },
    { nextId: 2, outcome: "error" },
    { nextId: 1, outcome: "success" },
    { nextId: 1, outcome: "error" },
  ])("ignores an older $outcome save after opening course $nextId", async ({ nextId, outcome }) => {
    const review = initialReview();
    review.courses = review.courses.slice(0, 2);
    let completeFirstSave!: (response: Response) => void;
    const firstSave = new Promise<Response>(resolve => { completeFirstSave = resolve; });
    let puts = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const detail = url.match(/^\/api\/scrape\/staged\/(\d+)\/evidence\?/);
      if (detail) return jsonResponse({ course: { ...review.courses[Number(detail[1]) - 1], rawData: { source: "official" } } });
      if (init?.method === "PUT") {
        puts++;
        if (puts === 1) return firstSave;
        expect(url).toBe(`/api/scrape/staged/${nextId}`);
        expect(JSON.parse(String(init.body)).courseName).toBe("New draft");
        return jsonResponse({ course: { ...review.courses[nextId - 1], courseName: "New draft" } });
      }
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    await user.click(within(screen.getByTestId("row-logical-course-1")).getByTitle("Edit"));
    await screen.findByDisplayValue("Course 1");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(puts).toBe(1));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await user.click(within(screen.getByTestId(`row-logical-course-${nextId}`)).getByTitle("Edit"));
    const name = await screen.findByDisplayValue(`Course ${nextId}`);
    await user.clear(name);
    await user.type(name, "New draft");

    act(() => {
      completeFirstSave(outcome === "success"
        ? jsonResponse({ course: { ...review.courses[0], courseName: "Old saved edit" } })
        : jsonResponse({ message: "Old save failed" }, 503));
    });
    await firstSave;
    expect(screen.getByDisplayValue("New draft")).toBeTruthy();
    expect(screen.queryByTestId("course-save-error")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(puts).toBe(2));
    await waitFor(() => expect(screen.queryByDisplayValue("New draft")).toBeNull());
  }, 15_000);

  it("restores quality without a retry after a saved edit reloads successfully", async () => {
    const review = initialReview();
    const oldQuality = { id: 1, score: 90, tier: "good", label: "Good", issues: [], breakdown: {} };
    review.courses = [{ ...review.courses[0], courseQuality: oldQuality }] as unknown as ScrapingInitialReviewState["courses"];
    const original = review.courses[0];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/1/evidence?jobId=repair-job&universityId=7")
        return jsonResponse({ course: { ...original, rawData: { source: "official" } } });
      if (url === "/api/scrape/staged/1" && init?.method === "PUT")
        return jsonResponse({ course: { ...original, courseName: "Edited course" } });
      if (url === "/api/scrape/staged/repair-job?view=summary")
        return jsonResponse({ courses: [{ ...original, courseName: "Edited course",
          courseQuality: { ...oldQuality, score: 100 } }] });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));
    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    const row = screen.getByTestId("row-logical-course-1");
    await user.click(within(row).getByTitle("Edit"));
    await screen.findByDisplayValue("Course 1");
    await user.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(within(row).getByText("100%")).toBeTruthy());
    expect(within(row).queryByText("90%")).toBeNull();
    expect(screen.queryByTestId("quality-unavailable-1")).toBeNull();
  });
});

describe("Scraping repair reviewer", () => {
  it("blocks PT-only normal review approval but submits mixed and eligible rows, leaving blocked selected", async () => {
    const review = initialReview();
    review.courses = [
      { ...review.courses[0], studyLoad: "PartTimeOnly" },
      { ...review.courses[1], studyLoad: "Fulltime/Parttime" },
      { ...review.courses[2], studyLoad: "FullTime" },
    ] as ScrapingInitialReviewState["courses"];
    const published = new Set<number>();
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/approve-selected") {
        const ids = JSON.parse(String(init?.body)).courseIds as number[];
        ids.forEach(id => published.add(id));
        return jsonResponse({ approvedIds: ids, approvedCount: ids.length, failed: [], attempted: ids.length });
      }
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: review.courses.filter(course => !published.has(course.id)) });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    expect((screen.getByTestId("button-approve-logical-course-1") as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByTestId("button-approve-logical-course-1").title).toMatch(/part-time-only/i);
    expect(screen.getByTestId("part-time-blocked-1").textContent).toBe("Blocked — Part-time only");
    expect(screen.getByTestId("part-time-blocked-1").classList.contains("text-red-800")).toBe(true);
    expect(screen.getByTestId("part-time-blocked-1").classList.contains("bg-red-50")).toBe(true);
    expect((screen.getByTestId("button-approve-logical-course-2") as HTMLButtonElement).disabled).toBe(false);
    const user = userEvent.setup();
    for (const id of [1, 2, 3]) {
      const checkbox = screen.getByTestId(`checkbox-logical-course-${id}`) as HTMLInputElement;
      if (!checkbox.checked) await user.click(checkbox);
    }
    await user.click(screen.getByRole("button", { name: "Approve (3 courses)" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => String(url) === "/api/scrape/staged/approve-selected")).toHaveLength(2));
    expect(fetchMock.mock.calls.filter(([url]) => String(url) === "/api/scrape/staged/approve-selected")
      .map(([, init]) => JSON.parse(String(init?.body)).courseIds)).toEqual([[2], [3]]);
    await waitFor(() => expect((screen.getByTestId("checkbox-logical-course-1") as HTMLInputElement).checked).toBe(true));
    expect(screen.getByTestId("button-approve-logical-course-1")).toBeTruthy();
    expect(screen.queryByTestId("button-approve-logical-course-2")).toBeNull();
  });

  it("shows linked Manchester/Birmingham campus rows as one unselected course and approves both staged IDs", async () => {
    const review = initialReview();
    const makeCampusRow = (id: number, courseLocation: string, fee: number) => ({
      ...review.courses[0],
      id,
      courseName: "MSc Healthcare Management",
      courseWebsite: "https://www.law.ac.uk/study/postgraduate/business/msc-healthcare-management/",
      courseLocation,
      degreeLevel: "Master",
      internationalFee: fee,
      currency: "GBP",
      feeTerm: "Annual",
      feeYear: 2026,
      extraction_method: {
        campus_fee_scope: { split_from_id: 190, original_name: "MSc Healthcare Management" },
        fee_variants: {
          selected: [{ amount: fee, currency: "GBP", year: 2026, period: "Annual", campus: courseLocation, study_variant: "Standard" }],
        },
      },
    });
    review.courses = [makeCampusRow(101, "Manchester", 18000), makeCampusRow(102, "Birmingham", 19500)] as ScrapingInitialReviewState["courses"];
    let submittedIds: number[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/approve-selected") {
        const courseIds = JSON.parse(String(init?.body)).courseIds as number[];
        submittedIds.push(...courseIds);
        return jsonResponse({ approvedIds: submittedIds, approvedCount: submittedIds.length, failed: [], attempted: courseIds.length });
      }
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    expect(screen.getByTestId("text-review-logical-course-count").textContent).toContain("1 course groups");
    expect(screen.getByTestId("text-review-entry-count").textContent).toContain("2 pending entries");
    expect(screen.getByText(/Campus-specific rows stay separate/)).toBeTruthy();
    expect(screen.getByTestId("text-campus-fees-101").textContent).toContain("Manchester:");
    expect(screen.getByTestId("text-campus-fees-101").textContent).toContain("18,000");
    expect(screen.getByTestId("text-campus-fees-101").textContent).toContain("Birmingham:");
    expect(screen.getByTestId("text-campus-fees-101").textContent).toContain("19,500");
    const checkbox = screen.getByTestId("checkbox-logical-course-101") as HTMLInputElement;
    expect(checkbox.checked).toBe(false);
    await userEvent.click(checkbox);
    expect((screen.getByRole("button", { name: "Approve (1 course)" }) as HTMLButtonElement).disabled).toBe(false);
    await userEvent.click(screen.getByRole("button", { name: "Approve (1 course)" }));
    await waitFor(() => expect(submittedIds.sort()).toEqual([101, 102]));
  });

  it("submits one staged course with multiple campus fees without choosing a fee", async () => {
    const review = initialReview();
    const selected = [17500, 19050].map((amount, index) => ({
      amount, currency: "GBP", year: 2026, period: "Full Course",
      campus: index ? "London" : "Outside London", study_variant: "Standard",
      source_url: "https://www.law.ac.uk/study/postgraduate/business/msc-healthcare-management/",
      snippet: "International Students | 2026 | Full Course",
    }));
    review.courses = [{
      ...review.courses[0], internationalFee: null,
      extraction_method: { fee_variants: { status: "range", selected, options: selected } },
    }] as ScrapingInitialReviewState["courses"];
    let approved = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/approve-selected") {
        expect(init?.method).toBe("POST");
        expect(JSON.parse(String(init?.body))).toEqual({ courseIds: [1], force: false });
        approved = true;
        return jsonResponse({ approvedIds: [1], approvedCount: 1, failed: [], attempted: 1 });
      }
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: approved ? [] : review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    expect(screen.queryByTestId("button-split-campus-fees")).toBeNull();
    expect(screen.getByRole("button", { name: "Approve (1 course)" })).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Approve (1 course)" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url) === "/api/scrape/staged/approve-selected")).toBe(true));
    await waitFor(() => expect(screen.queryByTestId("fee-summary-1")).toBeNull());
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/1/approve"))).toBe(false);
  });

  it("submits an unmatched course but leaves it selected and pending when the server cannot safely match locations", async () => {
    const review = initialReview();
    review.courses = [{
      ...review.courses[0], internationalFee: null,
      extraction_method: { fee_variants: { status: "range", selected: [], options: [] } },
    }] as ScrapingInitialReviewState["courses"];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/approve-selected") {
        expect(JSON.parse(String(init?.body))).toEqual({ courseIds: [1], force: false });
        return jsonResponse({ approvedIds: [], approvedCount: 0, splitCount: 0, failed: [{ id: 1, error: "Campus mapping is ambiguous" }], attempted: 1 });
      }
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    await userEvent.click(screen.getByRole("button", { name: "Approve (1 course)" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url) === "/api/scrape/staged/approve-selected")).toBe(true));
    await waitFor(() => expect(screen.getByRole("button", { name: "Approve (1 course)" }).hasAttribute("disabled")).toBe(false));
    expect(screen.getByTestId("fee-summary-1")).toBeTruthy();
  });

  it.each(["official_source_unavailable", "changed_cohort", "unverified_page", "unknown_private"])("renders sanitized approval guidance for %s on the actual review page", async (reasonCode) => {
    const review = initialReview();
    review.courses = review.courses.slice(0, 1);
    const bodies: Array<{ courseIds: number[]; force: boolean }> = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/approve-selected") {
        bodies.push(JSON.parse(String(init?.body)));
        return jsonResponse({ approvedIds: [], approvedCount: 0, failed: [
          { id: 1, reasonCode, error: "PRIVATE provider token=secret" },
        ], attempted: 1 });
      }
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: review.courses.map(course => ({
        ...course, lastQualificationApproval: reasonCode === "unknown_private" ? null : {
          rowId: course.id, jobId: course.scrapeJobId, universityId: course.universityId,
          reasonCode, attemptedAt: "2026-09-27T10:30:00Z",
        },
      })) });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));
    render(<ScrapingForTest initialReviewState={review} />);
    await userEvent.click(screen.getByRole("button", { name: "Approve (1 course)" }));
    if (reasonCode === "unknown_private") {
      await waitFor(() => expect(screen.getByRole("button", { name: "Approve (1 course)" }).hasAttribute("disabled")).toBe(false));
      expect(screen.queryByTestId("approval-failure-1")).toBeNull();
      expect(document.body.textContent).not.toContain("PRIVATE");
      return;
    }
    const notice = await screen.findByTestId("approval-failure-1");
    expect(notice.textContent).not.toContain("PRIVATE");
    if (reasonCode === "official_source_unavailable") {
      expect(notice.textContent).toContain("temporarily unavailable");
      await waitFor(() => expect(screen.getByRole("button", { name: "Retry approval" }).hasAttribute("disabled")).toBe(false));
      await userEvent.click(screen.getByRole("button", { name: "Retry approval" }));
      await waitFor(() => expect(bodies).toHaveLength(2));
      expect(bodies).toEqual([{ courseIds: [1], force: false }, { courseIds: [1], force: false }]);
    } else if (reasonCode === "changed_cohort") {
      expect(notice.textContent).toContain("joint parent has not been split");
      expect(screen.queryByRole("button", { name: "Preview current award cohort" })).toBeNull();
    } else if (reasonCode === "unverified_page") {
      expect(notice.textContent).toContain("no cohort change is confirmed");
    }
  });

  it("submits mixed uniform and range fees together, retaining only failed original IDs", async () => {
    const review = initialReview();
    const options = (amounts: number[]) => amounts.map((amount, index) => ({
      amount, currency: "GBP", year: 2026, period: "Full Course",
      campus: index ? "London" : "Outside London", study_variant: "Standard",
      source_url: "https://www.law.ac.uk/study/postgraduate/business/mba/",
      snippet: "International Students | 2026 | Full Course",
    }));
    review.courses = review.courses.slice(0, 2).map((course, index) => {
      const selected = options(index ? [17500, 19050] : [20600, 20600]);
      return {
        ...course, internationalFee: index ? null : 20600,
        extraction_method: { fee_variants: {
          status: index ? "range" : "uniform", selected, options: selected,
        } },
      };
    }) as ScrapingInitialReviewState["courses"];
    let approved = false;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/approve-selected") {
        const { courseIds, force } = JSON.parse(String(init?.body));
        expect(courseIds).toHaveLength(1);
        expect(force).toBe(false);
        if (courseIds[0] === 1) {
          approved = true;
          return jsonResponse({ approvedIds: [1], approvedCount: 1, splitCount: 0, failed: [], attempted: 1 });
        }
        return jsonResponse({ approvedIds: [], approvedCount: 0, splitCount: 0, failed: [{ id: 2, error: "Campus mapping is ambiguous" }], attempted: 1 });
      }
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: approved ? [review.courses[1]] : review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [{ id: 2, score: 40, tier: "risky", issues: [], breakdown: {} }] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    expect(screen.getByText(/One course can include multiple locations and their fee evidence/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Approve (2 courses)" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Approve (1 course)" }).hasAttribute("disabled")).toBe(false));
    expect(fetchMock.mock.calls.filter(([url]) => String(url) === "/api/scrape/staged/approve-selected")).toHaveLength(2);
    expect(screen.getByTestId("fee-summary-2")).toBeTruthy();
    expect(screen.queryByTestId("fee-summary-1")).toBeNull();
  });

  it("retains every selected course when the approval request fails", async () => {
    const review = initialReview();
    review.courses = review.courses.slice(0, 2);
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/scrape/staged/approve-selected")
        return new Response(JSON.stringify({ detail: "Approval temporarily unavailable" }), { status: 503 });
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    await userEvent.click(screen.getByRole("button", { name: "Approve (2 courses)" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url) === "/api/scrape/staged/approve-selected")).toBe(true));
    await waitFor(() => expect(screen.getByRole("button", { name: "Approve (2 courses)" }).hasAttribute("disabled")).toBe(false));
    expect(screen.getByText("Course 1")).toBeTruthy();
    expect(screen.getByText("Course 2")).toBeTruthy();
  });

  it("limits concurrent approval page fetches to two and shows live progress", async () => {
    const review = initialReview();
    review.courses = review.courses.slice(0, 4);
    let release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    let active = 0;
    let maxActive = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/scrape/staged/approve-selected") {
        const { courseIds } = JSON.parse(String(init?.body));
        expect(courseIds).toHaveLength(1);
        active++;
        maxActive = Math.max(maxActive, active);
        await gate;
        active--;
        return jsonResponse({ approvedIds: courseIds, approvedCount: 1, splitCount: 0, failed: [], attempted: 1 });
      }
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: [] });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    await userEvent.click(screen.getByRole("button", { name: "Approve (4 courses)" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => String(url) === "/api/scrape/staged/approve-selected")).toHaveLength(2));
    expect(screen.getByRole("button", { name: /Approving 0\/4/ })).toBeTruthy();
    release();
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => String(url) === "/api/scrape/staged/approve-selected")).toHaveLength(4));
    await waitFor(() => expect(screen.queryByRole("button", { name: /Approving \d+\/4/ })).toBeNull());
    expect(maxActive).toBe(2);
  });

  it("renders persisted campus fee evidence without requiring a manual fee choice", async () => {
    const review = initialReview();
    const options = [17500, 19050].map((amount, index) => ({
      amount, currency: "GBP", year: 2026, period: "Full Course",
      campus: index ? "London" : "Outside London", study_variant: "Standard",
      source_url: "https://www.law.ac.uk/study/postgraduate/business/msc-healthcare-management/",
      snippet: "International Students | 2026 | Full Course",
    }));
    review.courses = [{
      ...review.courses[0], internationalFee: null,
      extraction_method: { fee_variants: { status: "range", selected: options, options } },
    }] as ScrapingInitialReviewState["courses"];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    expect(screen.getByTestId(`fee-summary-${review.courses[0].id}`).textContent)
      .toBe("£17,500–£19,050 GBP · 2026 · Full Course");
    const approve = screen.getByTitle("Approve and publish this course") as HTMLButtonElement;
    expect(approve.disabled).toBe(false);
    expect(screen.queryByText("Choose a published fee before approval")).toBeNull();
  });

  it("does not require manual fee choices and submits all unresolved rows to safe bulk approval", async () => {
    const review = initialReview();
    const published = [
      { optionId: "annual-2026", amount: 17500, currency: "GBP", year: 2026, period: "Annual", campus: "London", studyVariant: "Standard", sourceUrl: "https://law.ac.uk/fees", snippet: "Annual 2026" },
      { optionId: "full-2027", amount: 17500, currency: "GBP", year: 2027, period: "Full Course", campus: "London", studyVariant: "Standard", sourceUrl: "https://law.ac.uk/fees", snippet: "Full course 2027" },
    ];
    const extraction = { fee_variants: { status: "range", selected: published.map(o => ({
      amount: o.amount, currency: o.currency, year: o.year, period: o.period,
      campus: o.campus, study_variant: o.studyVariant, source_url: o.sourceUrl, snippet: o.snippet,
    })), options: [] } };
    review.courses = review.courses.slice(0, 2).map(c => ({
      ...c, extraction_method: extraction,
      feeSelection: { snapshotToken: `token-${c.id}`, options: published, selectedOptionId: null },
    })) as ScrapingInitialReviewState["courses"];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/fee-selection")) {
        const { optionId } = JSON.parse(String(init?.body));
        return jsonResponse({ success: true, course: {
          ...review.courses.find(c => url.includes(`/${c.id}/`)),
          internationalFee: 17500, currency: "GBP", feeYear: 2027, feeTerm: "Full Course",
          feeSelection: { snapshotToken: "token-1", options: published, selectedOptionId: optionId },
        } });
      }
      if (url === "/api/scrape/staged/approve-selected") {
        const { courseIds, force } = JSON.parse(String(init?.body));
        expect(courseIds).toHaveLength(1);
        expect(force).toBe(false);
        return courseIds[0] === 1
          ? jsonResponse({ approvedIds: [1], approvedCount: 1, splitCount: 0, failed: [], attempted: 1 })
          : jsonResponse({ approvedIds: [], approvedCount: 0, splitCount: 0, failed: [{ id: 2, error: "Select a fee option from the source" }], attempted: 1 });
      }
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    expect(screen.getByRole("button", { name: "Approve (2 courses)" })).toBeTruthy();
    expect(screen.queryByText("Choose a published fee before approval")).toBeNull();
    expect(screen.queryByTestId("fee-choice-1-full-2027")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Approve (2 courses)" }));
    await waitFor(() => expect(fetchMock.mock.calls.filter(args => String(args[0]) === "/api/scrape/staged/approve-selected")).toHaveLength(2));
  });

  it.each(["missing", "unverified"] as const)("distinguishes verified IELTS from %s academic requirements", (academicState) => {
    const review = initialReview();
    review.courses = [{
      ...review.courses[0], courseName: "Verified English, unresolved academics", ieltsOverall: 6.5,
      requirementStatus: {
        academic: { state: academicState },
        englishComponents: { state: "verified", sourceUrl: "https://uni.test/english" },
      },
    }] as ScrapingInitialReviewState["courses"];
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({})));
    render(<ScrapingForTest initialReviewState={review} />);
    const row = screen.getByText("Verified English, unresolved academics").closest("tr")!;
    expect(within(row).getByText("IELTS verified")).toBeTruthy();
    expect(within(row).queryByText("Unverified")).toBeNull();
    expect(within(row).getByText(/^Academic (missing|unverified)$/)).toBeTruthy();
    const ielts = within(row).getByText("IELTS verified").closest("td")!;
    expect(within(ielts).getByText("6.5")).toBeTruthy();
    expect(within(ielts).getByRole("link", { name: "Official source" }).getAttribute("href")).toBe("https://uni.test/english");
  });

  it.each([6.0, 6.5, null])("keeps available IELTS %s visible alongside Unverified", async (score) => {
    const review = initialReview();
    review.courses = [{
      ...review.courses[0],
      courseName: "Course with unverified English",
      ieltsOverall: score,
      requirementStatus: {
        academic: { state: "numeric" },
        englishComponents: {
          state: "unknown",
          missingFields: ["ielts_writing"],
          sourceUrl: "https://uni.test/english",
        },
      },
    }] as ScrapingInitialReviewState["courses"];
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({})));
    render(<ScrapingForTest initialReviewState={review} />);
    const row = screen.getByText("Course with unverified English").closest("tr")!;
    const cells = within(row).getAllByRole("cell");
    const ielts = cells.find(cell => cell.textContent?.includes("Unverified")
      && (score === null || cell.textContent.includes(String(score)))
      && !cell.textContent.includes("Course with unverified English"))!;
    expect(ielts).toBeTruthy();
    expect(within(ielts).getByText("Unverified")).toBeTruthy();
    if (score !== null) {
      expect(within(ielts).getByText(String(score))).toBeTruthy();
      expect(within(ielts).getByText(/Missing:.*Writing/i)).toBeTruthy();
      expect(within(ielts).getByRole("link", { name: "Official source" }).getAttribute("href"))
        .toBe("https://uni.test/english");
    } else {
      expect(ielts.textContent).toBe("Unverified");
    }
  });

  it("normalizes snake-case requirement status without inventing a numeric score", () => {
    const status = normalizeRequirementStatus({
      academic: {
        state: "qualification_based",
        requirement_text: "A recognised bachelor degree in a related discipline",
        source_url: "https://uni.test/entry",
      },
      english_components: {
        state: "missing",
        missing_fields: ["ielts_listening", "ielts_writing"],
      },
    });
    expect(status?.academic.requirementText).toBe("A recognised bachelor degree in a related discipline");
    expect(status?.academic.sourceUrl).toBe("https://uni.test/entry");
    expect(status?.englishComponents.missingFields).toEqual(["ielts_listening", "ielts_writing"]);
    expect(requirementRepairFields({ requirementStatus: status })).toEqual(["english_requirements"]);
  });

  it("keeps the overall-only IELTS state without requesting a band repair", () => {
    const status = normalizeRequirementStatus({
      academic: { state: "missing" },
      englishComponents: {
        state: "overall_only",
        sourceUrl: "https://uni.test/entry",
        missingFields: ["ielts_listening", "ielts_speaking", "ielts_writing", "ielts_reading"],
      },
    });
    expect(status?.englishComponents.state).toBe("overall_only");
    expect(requirementRepairFields({ requirementStatus: status })).not.toContain("english_requirements");
  });

  it("renders qualification evidence and IELTS component gaps even with an overall score", async () => {
    const review = initialReview();
    review.courses = [{
      ...review.courses[0],
      courseName: "Master of Evidence",
      academicScore: null,
      ieltsOverall: 6.5,
      completeness: 100,
      requirementStatus: {
        academic: {
          state: "qualification_based",
          requirementText: "A recognised bachelor degree in a related discipline",
          sourceUrl: "https://uni.test/entry",
        },
        englishComponents: {
          state: "missing",
          missingFields: ["ielts_listening", "ielts_writing"],
          sourceUrl: "https://uni.test/english",
        },
      },
    }] as ScrapingInitialReviewState["courses"];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));

    render(<ScrapingForTest initialReviewState={review} />);
    expect(screen.getByText("Verified qualification requirement")).toBeTruthy();
    expect(screen.getByText(/A recognised bachelor degree/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Official requirement source" }).getAttribute("href"))
      .toBe("https://uni.test/entry");
    expect(screen.getByText("Missing: Listening, Writing")).toBeTruthy();
    expect(screen.queryByText("100%")).toBeNull();
  });

  it("sends every unresolved requirement group through the durable Fix request", async () => {
    const review = initialReview();
    review.courses = [{
      ...review.courses[0],
      requirementStatus: {
        academic: { state: "missing" },
        englishComponents: { state: "missing", missingFields: ["ielts_reading"] },
      },
    }] as ScrapingInitialReviewState["courses"];
    let requestBody: Record<string, unknown> | null = null;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      if (url === "/api/scrape/staged/analyze") {
        return jsonResponse({ total: 1, courses_with_url: 1, issues: [] });
      }
      if (url === "/api/scrape/staged/fix-jobs") {
        requestBody = JSON.parse(String(init?.body));
        return jsonResponse({
          jobId: "requirements-fix", sourceJobId: "repair-job", targetFields: [],
          status: "queued", total: 1, queued: 1, running: 0, completed: 0,
          noProgress: 0, failed: 0, processed: 0, results: [], errorMessage: null,
        });
      }
      return jsonResponse({});
    }));

    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    await user.click(screen.getByRole("button", { name: "Smart Fix (1)" }));
    const dialog = await screen.findByRole("dialog", { name: "Review Before Smart Fix" });
    await user.click(within(dialog).getByRole("button", { name: "Confirm Smart Fix (1)" }));
    await waitFor(() => expect(requestBody).not.toBeNull());
    expect(requestBody).toMatchObject({
      ids: [1],
      targetFields: [
        "academic_level", "academic_score", "score_type", "other_requirement",
        "english_requirements",
      ],
    });
    expect(requestBody).toEqual(expect.objectContaining({
      targetFields: expect.not.arrayContaining(["requirement_status"]),
    }));
    expect(localStorage.getItem("activeBulkFixJob")).toBe("requirements-fix");
  });

  it("opens the official-source recovery form for unresolved requirements", async () => {
    const review = initialReview();
    review.courses = [{
      ...review.courses[0],
      requirementStatus: {
        academic: { state: "unverified" },
        englishComponents: { state: "unknown" },
      },
    }] as ScrapingInitialReviewState["courses"];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      if (url.endsWith("/course-reports")) return jsonResponse({ reports: [], source_exclusions: {} });
      return jsonResponse({});
    }));
    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    await user.click(screen.getByRole("button", { name: "Add an official source for recovery" }));
    expect(await screen.findByText("Official course URLs (one per line; processed in bounded batches)")).toBeTruthy();
    expect(screen.getByTestId("input-report-urls")).toBeTruthy();
    expect((screen.getByTestId("select-report-kind") as HTMLSelectElement).value).toBe("incorrect");
    expect((screen.getByTestId("input-report-urls") as HTMLTextAreaElement).value)
      .toBe("https://example.test/courses/1");
    expect((screen.getByTestId("checkbox-report-english") as HTMLInputElement).checked).toBe(true);
    expect((screen.getByTestId("checkbox-report-other") as HTMLInputElement).checked).toBe(true);
  });

  it("does not call an all-no-progress Fix successful", () => {
    expect(getFixResultHeading({
      total: 3,
      updated: 0,
      skipped: 3,
      errors: 0,
    })).toBe("No progress");
  });

  it("keeps 161 unresolved IELTS checks partial even when numeric gap analysis is empty", () => {
    expect(getFixResultHeading({
      smart: false, total: 176, updated: 15, skipped: 0, errors: 0,
      beforeIssues: [], afterIssues: [], afterAnalysisComplete: true,
      requestedFields: ["ielts_overall"],
      courseResults: [{ id: 1, ok: true, outcome: "no_progress" }],
    })).toBe("Partially successful");
  });

  it("does not turn an unchanged English-evidence check into success after reload", () => {
    expect(getFixResultHeading({
      total: 1, updated: 0, skipped: 0, errors: 0,
      afterIssues: [], afterAnalysisComplete: true, requestedFields: ["ielts_overall"],
      courseResults: [{ id: 1, ok: true, outcome: "no_progress" }],
    })).toBe("No progress");
  });

  it("uses unchanged requested gaps instead of unrelated updates for the result heading", () => {
    const issue = {
      field: "international_fee",
      label: "International Fee",
      missing: 3,
      total: 3,
      current_pct: 0,
      expected_fill_pct: 80,
    };
    expect(getFixResultHeading({
      total: 3,
      updated: 3,
      skipped: 0,
      errors: 0,
      beforeIssues: [issue],
      afterIssues: [issue],
      afterAnalysisComplete: true,
    })).toBe("No progress");
  });

  it("reports a remaining requested gap as partial after the preview state is lost", () => {
    const remainingFee = {
      field: "international_fee",
      label: "International Fee",
      missing: 1,
      total: 4,
      current_pct: 75,
      expected_fill_pct: 90,
    };
    expect(getFixResultHeading({
      total: 4,
      updated: 4,
      skipped: 0,
      errors: 0,
      beforeIssues: [],
      afterIssues: [remainingFee],
      afterAnalysisComplete: true,
      requestedFields: ["international_fee", "study_mode"],
      valueUpdatedFields: ["international_fee", "study_mode"],
    })).toBe("Partially successful");
  });

  it("maps component updates to their requested Fix field groups", () => {
    expect(isRequestedFixField("pte_overall", ["english_requirements"])).toBe(true);
    expect(isRequestedFixField("requirement_status", ["academic_score"])).toBe(true);
    expect(isRequestedFixField("fee_term", ["international_fee"])).toBe(true);
    expect(isRequestedFixField("duration", ["international_fee"])).toBe(false);
  });

  it("forces a fresh authenticated staged-course request when Refresh is clicked", async () => {
    const review = initialReview();
    const stagedRequests: RequestInit[] = [];

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url === "/api/scrape/staged/repair-job?view=summary") {
        stagedRequests.push(init ?? {});
        return jsonResponse(review.courses);
      }
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      return jsonResponse({});
    }));

    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);

    const refreshButton = screen.getByTitle(
      "Reload staged courses and refresh quality scores",
    ) as HTMLButtonElement;
    await user.click(refreshButton);

    await waitFor(() => expect(stagedRequests).toHaveLength(1));
    expect(stagedRequests[0]).toMatchObject({
      credentials: "include",
      cache: "no-store",
    });
    await waitFor(() => {
      expect(refreshButton.disabled).toBe(false);
    });
  });

  it("loads and selects all expanded campus rows despite legacy source counters, without URL/name dedup", async () => {
    const review = initialReview();
    review.courses = Array.from({ length: 90 }, (_, i) => ({
      ...review.courses[0], id: i + 1, courseName: "Same programme",
      courseWebsite: "https://example.test/shared",
    }));
    const expanded = Array.from({ length: 142 }, (_, i) => ({
      ...review.courses[0], id: i + 1, courseLocation: `Campus ${i + 1}`,
    }));
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url === "/api/scrape/staged/repair-job?view=summary")
        return jsonResponse({ courses: expanded.map(c => ({
          ...c, courseQuality: { id: c.id, score: 96, issues: [] },
        })), lastScrape: { staged: 90 } });
      return jsonResponse({});
    }));
    render(<ScrapingForTest initialReviewState={review} />);
    await userEvent.setup().click(screen.getByTitle("Reload staged courses and refresh quality scores"));
    await waitFor(() => expect(screen.getByText("142 pending entries in this review")).toBeTruthy());
    expect(screen.getByRole("button", { name: "Approve (142 courses)" })).toBeTruthy();
    expect(screen.getAllByText("Same programme")).toHaveLength(142);
    expect(screen.queryByText("Unrelated")).toBeNull();
  }, 20000);

  it("groups summary-only campus splits, selects both persisted rows, and edits the displayed location clone", async () => {
    const review = initialReview();
    const base = review.courses[0];
    const makeRow = (id: number, location: string, scoped: string[], fee: number) => ({
      ...base, id, universityId: 7, scrapeJobId: "repair-job",
      courseName: `MSc Healthcare Management — ${location}`,
      courseWebsite: "https://example.edu/msc-healthcare-management/",
      courseLocation: location, degreeLevel: "Master", status: "pending",
      feeYear: 2026, feeTerm: "Annual", currency: "GBP", internationalFee: fee,
      extractionMethod: { campus_fee_scope: {
        split_from_id: 72, original_name: "MSc Healthcare Management", locations: scoped,
      } },
      feeVariants: { selected: [{ campus: "Outside London", amount: fee,
        year: 2026, period: "Annual", study_variant: "Standard" }] },
      evidenceLoaded: false, evidenceCount: 1,
    });
    const rows = [makeRow(101, "Manchester", ["Manchester"], 18000),
      makeRow(102, "Birmingham", ["Birmingham", "Leeds"], 19500)];
    review.courses = rows as unknown as ScrapingInitialReviewState["courses"];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: rows });
      if (url === "/api/scrape/staged/101/evidence?jobId=repair-job&universityId=7")
        return jsonResponse({ course: { ...rows[0], rawData: { original: "kept" }, evidence: [] } });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    await user.click(screen.getByTitle("Reload staged courses and refresh quality scores"));
    expect(await screen.findByText("1 course groups")).toBeTruthy();
    expect(screen.getByText("2 pending entries in this review")).toBeTruthy();
    expect(screen.getAllByTestId("row-logical-course-101")).toHaveLength(1);
    const group = screen.getByTestId("row-logical-course-101");
    expect(group.textContent).toContain("Manchester: GBP 18,000");
    expect(group.textContent).toContain("Birmingham: GBP 19,500");
    expect(group.textContent).toContain("Leeds: GBP 19,500");
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/101/evidence?"))).toBe(false);
    await user.click(screen.getByTestId("checkbox-logical-course-101"));
    expect(screen.getByRole("button", { name: "Approve (1 course)" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Smart Fix (2)" })).toBeTruthy();
    await user.click(within(group).getByTitle("Edit"));
    expect(await screen.findByDisplayValue("MSc Healthcare Management — Manchester")).toBeTruthy();
    expect(fetchMock.mock.calls.some(([input]) =>
      String(input) === "/api/scrape/staged/101/evidence?jobId=repair-job&universityId=7")).toBe(true);
    await user.keyboard("{Escape}");
  }, 20000);

  it.each([false, true])("keeps multi-location staged courses as one row across refresh, deselection=%s", async (deselect) => {
    const review = initialReview();
    review.courses = [{
      ...review.courses[0], courseLocation: "London, Leeds",
      extractionMethod: { fee_variants: { status: "range", selected: [], options: [] },
        campus_fee_scope: { locations: ["London", "Leeds"] } },
    }] as ScrapingInitialReviewState["courses"];
    let loaded = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url === "/api/scrape/staged/repair-job?view=summary")
        return jsonResponse({ courses: review.courses.slice(0, ++loaded) });
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ScrapingForTest initialReviewState={review} />);
    if (deselect) {
      const tableRow = screen.getByText("Course 1").closest("tr")!;
      await userEvent.click(within(tableRow).getByRole("checkbox"));
    }
    await userEvent.click(screen.getByTitle("Reload staged courses and refresh quality scores"));
    await waitFor(() => expect(screen.getByRole("button", { name: `Approve (${deselect ? 0 : 1} course${deselect ? "s" : ""})` })).toBeTruthy());
    expect(screen.getByText("1 pending entries in this review")).toBeTruthy();
    expect(screen.getByText("London, Leeds")).toBeTruthy();
    await userEvent.click(screen.getByTitle("Reload staged courses and refresh quality scores"));
    await waitFor(() => expect(loaded).toBe(2));
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/prepare-campus-courses"))).toHaveLength(0);
  });

  it("renders target field summaries from a completed background Fix job", async () => {
    const review = initialReview();
    const fixBodies: Array<{
      ids: number[];
      universityId: number;
      sourceJobId: string;
      targetFields: string[];
      forceFields: string[];
      forceReasons: Record<string, string>;
    }> = [];
    let analyzeCalls = 0;

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);

      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse(review.courses);
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);

      if (url === "/api/scrape/staged/analyze") {
        analyzeCalls += 1;
        const body = JSON.parse(String(init?.body));
        return jsonResponse({
          total: body.ids.length,
          courses_with_url: body.ids.length,
          issues: analyzeCalls <= 2
            ? [{ field: "international_fee", label: "Missing fee", missing: body.ids.length, total: body.ids.length, current_pct: 0, expected_fill_pct: 80 }]
            : [],
        });
      }

      if (url === "/api/scrape/staged/fix-jobs") {
        const body = JSON.parse(String(init?.body));
        fixBodies.push(body);
        return jsonResponse({
          jobId: "fix-test",
          sourceJobId: "repair-job",
          status: "queued",
          total: 51,
          queued: 51,
          running: 0,
          completed: 0,
          noProgress: 0,
          failed: 0,
          processed: 0,
          results: [],
          errorMessage: null,
        });
      }

      if (url === "/api/scrape/staged/fix-jobs/fix-test") {
        return jsonResponse({
          jobId: "fix-test",
          sourceJobId: "repair-job",
          status: "completed",
          total: 51,
          queued: 0,
          running: 0,
          completed: 50,
          noProgress: 1,
          failed: 0,
          processed: 51,
          results: [
            {
              id: 1,
              ok: true,
              outcome: "completed",
              updated_fields: ["international_fee", "ielts_overall"],
              refreshed_evidence_fields: ["duration"],
            },
            {
              id: 51,
              ok: true,
              outcome: "completed",
              updated_fields: ["ielts_overall"],
              refreshed_evidence_fields: ["study_mode", "international_fee"],
            },
            {
              id: 2,
              course_name: "Master of Applied Science",
              ok: true,
              outcome: "no_progress",
              updated_fields: [],
              refreshed_evidence_fields: [],
              reason: "Requested target fields and selected evidence were unchanged",
            },
          ],
          errorMessage: null,
        });
      }

      return jsonResponse({});
    }));

    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);

    const selectAll = screen.getAllByRole("checkbox")[0];
    await user.click(selectAll);
    await user.click(selectAll);
    await user.click(screen.getByRole("button", { name: "Smart Fix (51)" }));
    const previewDialog = await screen.findByRole("dialog", {
      name: "Review Before Smart Fix",
      description: "Review the pending re-extraction action before applying it to the selected courses.",
    });
    await user.click(within(previewDialog).getByRole("button", { name: "Confirm Smart Fix (51)" }));

    const dialog = await screen.findByRole("dialog", {
      name: "Fix Results",
      description: "Review the completed re-extraction summary for the selected courses.",
    }, { timeout: 6000 });
    expect(within(dialog).getByText("Processed 51 of 51")).toBeTruthy();
    expect(within(dialog).getByText("Successful")).toBeTruthy();
    expect(within(dialog).getByText("· 1 checked — unchanged")).toBeTruthy();
    expect(within(dialog).queryByText(/1 skipped/)).toBeNull();
    const valueSummary = within(dialog).getByText("Requested values updated").parentElement;
    const sourceSummary = within(dialog).getByText("Sources refreshed — values unchanged").parentElement;
    expect(valueSummary?.textContent).toContain("IELTS, International Fee");
    expect(sourceSummary?.textContent).toContain("Duration, Study Mode");
    expect(sourceSummary?.textContent).not.toContain("IELTS");
    expect(sourceSummary?.textContent).not.toContain("International Fee");
    expect(within(dialog).getByText(
      "Master of Applied Science (Course 2) — Requested target fields and selected evidence were unchanged",
    )).toBeTruthy();

    expect(fixBodies).toHaveLength(1);
    expect(fixBodies[0]).toEqual({
      smart: true,
      ids: Array.from({ length: 51 }, (_, index) => index + 1),
      universityId: 7,
      sourceJobId: "repair-job",
      targetFields: ["international_fee"],
      forceFields: [],
      forceReasons: {},
    });
  }, 10_000);

  it("refreshes an old one-course result to the running cross-session repair without starting work", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const review = initialReview();
    localStorage.setItem("activeBulkFixJob", "old-fix");
    const old = {
      jobId: "old-fix", sourceJobId: "repair-job", targetFields: ["ielts_overall"],
      status: "completed", total: 1, processed: 1, queued: 0, running: 0,
      completed: 1, noProgress: 0, failed: 0, results: [],
      createdAt: "2026-11-12T01:00:00Z",
    };
    const current = { ...old, jobId: "new-fix", status: "running", total: 139,
      processed: 50, completed: 43, queued: 84, running: 5, noProgress: 5,
      alreadyResolved: 2, createdAt: "2026-11-12T02:00:00Z" };
    let lookups = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _options?: RequestInit) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) {
        return jsonResponse(++lookups === 1 ? old : current);
      }
      if (url.endsWith("/old-fix")) return jsonResponse(old);
      if (url.endsWith("/new-fix")) return jsonResponse(current);
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse(review.courses);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);
    try {
      render(<ScrapingForTest initialReviewState={review} />);
      await screen.findByText("1/1 processed");
      await vi.advanceTimersByTimeAsync(15001);
      await screen.findByText("50/139 processed");
      expect(localStorage.getItem("activeBulkFixJob")).toBe("new-fix");
      expect(fetchMock.mock.calls.every((call) => !(call[1] as RequestInit | undefined)?.method
        || (call[1] as RequestInit).method === "GET")).toBe(true);
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  });

  it("reopens saved English corrections without counting them as unchanged or replaying repairs", async () => {
    const review = initialReview();
    localStorage.setItem("activeBulkFixJob", "saved-english");
    const writes: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (init?.method && init.method !== "GET") writes.push(url);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse(review.courses);
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      if (url === "/api/scrape/staged/analyze") return jsonResponse({ total: 2, issues: [] });
      if (url === "/api/scrape/staged/fix-jobs/saved-english") return jsonResponse({
        jobId: "saved-english", sourceJobId: "repair-job", targetFields: ["pte_overall", "toefl_overall"],
        status: "completed", total: 2, queued: 0, running: 0, completed: 0,
        noProgress: 2, failed: 0, processed: 2, skipped: 0, errorMessage: null,
        results: [
          { id: 1, ok: true, attempted: true, outcome: "no_progress",
            updated_fields: ["pte_overall"], reason_code: "requested_values_updated" },
          { id: 2, ok: true, attempted: true, outcome: "no_progress",
            updated_fields: [], reason: "Official verification remains unresolved" },
        ],
      });
      return jsonResponse({});
    }));
    render(<ScrapingForTest initialReviewState={review} />);
    await userEvent.setup().click(await screen.findByRole("button", { name: "View Fix results" }));
    const dialog = await screen.findByRole("dialog", { name: "Fix Results" });
    expect(within(dialog).getByText("Partially successful")).toBeTruthy();
    expect(within(dialog).getByText("· 1 checked — unresolved")).toBeTruthy();
    expect(within(dialog).getByText("1 courses with field values corrected")).toBeTruthy();
    expect(within(dialog).queryByText("· 2 checked — unresolved")).toBeNull();
    expect(writes.every((url) => url === "/api/scrape/staged/analyze")).toBe(true);
  });

  it("restores a completed background Fix with errors and opens its detailed results", async () => {
    const review = initialReview();
    localStorage.setItem("activeBulkFixJob", "restored-fix");

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse(review.courses);
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      if (url === "/api/scrape/staged/analyze") {
        return jsonResponse({ total: 3, courses_with_url: 3, issues: [] });
      }
      if (url === "/api/scrape/staged/fix-jobs/restored-fix") {
        return jsonResponse({
          jobId: "restored-fix",
          sourceJobId: "repair-job",
          targetFields: ["international_fee"],
          status: "completed_with_errors",
          total: 3,
          queued: 0,
          running: 0,
          completed: 1,
          noProgress: 1,
          failed: 1,
          processed: 3,
          results: [
            {
              id: 1,
              ok: true,
              outcome: "completed",
              updated_fields: ["international_fee"],
              refreshed_evidence_fields: ["duration"],
            },
            {
              id: 2,
              ok: true,
              outcome: "no_progress",
              updated_fields: [],
              refreshed_evidence_fields: [],
              reason: "International fee remained unavailable",
            },
            {
              id: 3,
              ok: false,
              outcome: "failed",
              error: "Course page timed out",
            },
          ],
          errorMessage: null,
        });
      }
      return jsonResponse({});
    }));

    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);

    const viewResults = await screen.findByRole("button", { name: "View Fix results" });
    expect(screen.queryByRole("dialog", { name: "Fix Results" })).toBeNull();
    await user.click(viewResults);

    const dialog = await screen.findByRole("dialog", { name: "Fix Results" });
    expect(within(dialog).getByText("Processed 2 of 3")).toBeTruthy();
    expect(within(dialog).getByText("· 1 failed")).toBeTruthy();
    expect(within(dialog).getByText("Requested values updated")).toBeTruthy();
    expect(within(dialog).getByText("International Fee")).toBeTruthy();
    expect(within(dialog).getByText("Sources refreshed — values unchanged")).toBeTruthy();
    expect(within(dialog).getByText("Duration")).toBeTruthy();
    expect(within(dialog).getByText(
      "Course 2 — International fee remained unavailable",
    )).toBeTruthy();
    expect(within(dialog).getByText("Course 3 — Course page timed out")).toBeTruthy();
  });

  it("restores the exact Smart Fix review, analyzes its IDs, and opens a prefilled official URL report", async () => {
    const review = initialReview();
    localStorage.setItem("activeBulkFixJob", "smart-restored");
    localStorage.setItem("bulkFixBefore:smart-restored", JSON.stringify([
      { field: "international_fee", label: "Fee", missing: 1, total: 1, current_pct: 0, expected_fill_pct: 0 },
    ]));
    const analyses: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse(review.courses);
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      if (url === "/api/scrape/staged/analyze") {
        analyses.push(JSON.parse(String(init?.body)));
        return jsonResponse({ total: 1, courses_with_url: 1, issues: [{ field: "international_fee", label: "Fee", missing: 1 }] });
      }
      if (url === "/api/scrape/staged/fix-jobs/smart-restored") return jsonResponse({
        jobId: "smart-restored", sourceJobId: "repair-job", smart: true,
        targetFields: ["international_fee"], status: "completed", total: 1,
        queued: 0, running: 0, completed: 0, noProgress: 1, failed: 0,
        processed: 1, attempted: 1, notAttempted: 0, skipped: 0, alreadyResolved: 0,
        results: [{ id: 1, ok: true, attempted: true, outcome: "no_progress",
          target_fields: ["international_fee"], resolved_fields: [], unresolved_fields: ["international_fee"],
          reason_code: "unresolved_after_official_recovery", next_action: "report_official_url" }],
      });
      return jsonResponse({});
    }));
    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    await user.click(await screen.findByRole("button", { name: "View Fix results" }));
    const dialog = await screen.findByRole("dialog", { name: "Fix Results" });
    expect(within(dialog).getByText("No progress")).toBeTruthy();
    expect(within(dialog).getByText("Before vs After")).toBeTruthy();
    expect(analyses).toEqual([{ ids: [1], universityId: 7 }]);
    await user.click(within(dialog).getByText("Attempted — unchanged: Selected issues remain after official-source recovery (1)"));
    await user.click(within(dialog).getByRole("button", { name: "Report official URL" }));
    expect(await screen.findByDisplayValue("https://example.test/courses/1")).toBeTruthy();
    expect((screen.getByTestId("input-report-description") as HTMLTextAreaElement).value).toContain("International Fee");
  }, 15000);

  it("requires reasons for forced fields and sends them with the union of detected targets", async () => {
    const review = initialReview();
    const fixBodies: Array<{
      targetFields: string[];
      forceFields: string[];
      forceReasons: Record<string, string>;
    }> = [];

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse(review.courses);
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      if (url === "/api/scrape/staged/analyze") {
        const body = JSON.parse(String(init?.body));
        return jsonResponse({
          total: body.ids.length,
          courses_with_url: body.ids.length,
          issues: [{ field: "ielts_overall", label: "Missing IELTS", missing: body.ids.length, total: body.ids.length, current_pct: 0, expected_fill_pct: 80 }],
        });
      }
      if (url === "/api/scrape/staged/fix-jobs") {
        fixBodies.push(JSON.parse(String(init?.body)));
        return jsonResponse({
          jobId: "forced-fix",
          sourceJobId: "repair-job",
          status: "queued",
          total: 51,
          queued: 51,
          running: 0,
          completed: 0,
          noProgress: 0,
          failed: 0,
          processed: 0,
          results: [],
          errorMessage: null,
        });
      }
      return jsonResponse({});
    }));

    const user = userEvent.setup();
    render(<ScrapingForTest initialReviewState={review} />);
    const selectAll = screen.getAllByRole("checkbox")[0];
    await user.click(selectAll);
    await user.click(selectAll);
    await user.click(screen.getByRole("button", { name: "Smart Fix (51)" }));

    const previewDialog = await screen.findByRole("dialog", { name: "Review Before Smart Fix" });
    expect(previewDialog.classList.contains("h-[calc(100dvh-2rem)]")).toBe(true);
    expect(previewDialog.classList.contains("max-h-[calc(100dvh-2rem)]")).toBe(true);
    expect(previewDialog.classList.contains("overflow-hidden")).toBe(true);
    expect(within(previewDialog).getByText(/Existing values will be overwritten/).closest(".overflow-y-auto")).not.toBeNull();
    expect(within(previewDialog).getByText(/Existing values will be overwritten/)).toBeTruthy();
    await user.click(within(previewDialog).getByLabelText("Force International Fee"));
    await user.click(within(previewDialog).getByLabelText("Force Course Location"));
    await user.click(within(previewDialog).getByLabelText("Force English Requirements"));
    await user.click(within(previewDialog).getByLabelText("Force Intake"));

    const confirmButton = within(previewDialog).getByRole("button", { name: "Confirm Smart Fix (51)" });
    expect((confirmButton as HTMLButtonElement).disabled).toBe(true);
    const reasonInputs = within(previewDialog).getAllByLabelText(/Correction reason/);
    fireEvent.change(reasonInputs[0], { target: { value: "Published fee is outdated" } });
    fireEvent.change(reasonInputs[1], { target: { value: "Campus list is incomplete" } });
    fireEvent.change(reasonInputs[2], { target: { value: "English scores are incorrect" } });
    fireEvent.change(reasonInputs[3], { target: { value: "Intake includes unrelated months" } });
    expect((confirmButton as HTMLButtonElement).disabled).toBe(false);
    await user.click(confirmButton);

    await waitFor(() => expect(fixBodies).toHaveLength(1));
    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog", { name: "Review Before Smart Fix" })).toBeNull();
    });
    expect(localStorage.getItem("activeBulkFixJob")).toBe("forced-fix");
    expect(fixBodies[0]).toMatchObject({
      smart: true,
      targetFields: [
        "ielts_overall",
        "international_fee",
        "course_location",
        "english_requirements",
        "intake_months",
      ],
      forceFields: [
        "international_fee",
        "course_location",
        "english_requirements",
        "intake_months",
      ],
      forceReasons: {
        international_fee: "Published fee is outdated",
        course_location: "Campus list is incomplete",
        english_requirements: "English scores are incorrect",
        intake_months: "Intake includes unrelated months",
      },
    });
  }, 10_000);

  it("renders a completed bulk-fix banner as a warning when only sourceUnchecked > 0", async () => {
    const review = initialReview();
    localStorage.setItem("activeBulkFixJob", "time-limited-fix");

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse(review.courses);
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      if (url === "/api/scrape/staged/fix-jobs/time-limited-fix") {
        return jsonResponse({
          jobId: "time-limited-fix",
          sourceJobId: "repair-job",
          targetFields: ["ielts_overall"],
          status: "completed",
          total: 2,
          queued: 0,
          running: 0,
          completed: 0,
          noProgress: 0,
          failed: 0,
          sourceUnchecked: 2,
          processed: 2,
          results: [],
          errorMessage: null,
        });
      }
      return jsonResponse({});
    }));

    render(<ScrapingForTest initialReviewState={review} />);

    const heading = await screen.findByText("Background Fix finished — review results");
    const banner = heading.closest("div.rounded-lg.border");
    expect(banner).not.toBeNull();
    expect(banner?.className).toContain("border-orange-200");
    expect(banner?.className).toContain("bg-orange-50");
    expect(banner?.className).not.toContain("border-slate-200");
    expect(banner?.querySelector("svg.text-orange-600")).not.toBeNull();
    expect(banner?.querySelector("svg.text-slate-600")).toBeNull();
    expect(within(banner as HTMLElement).getByText("2 not checked (time limit, values unchanged)")).toBeTruthy();
  });
});
it("keeps the university conversation available for an opened review with zero pending rows", async () => {
  const jobId = "approved-review";
  const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
    const url = String(input);
    if (url === `/api/scrape/jobs/${jobId}/assistant`) return jsonResponse({
      threadId: "t1", status: "ready", phase: "", error: null, universityName: "Aston University",
      messages: [{ threadId: "t1", jobId, position: 0, role: "assistant", content: "All 149 rows were approved.",
        createdAt: "2026-02-01T00:00:00Z" }],
    });
    if (url.startsWith(`/api/scrape/jobs/${jobId}/assistant/history?`)) return jsonResponse({
      messages: [{ threadId: "t0", jobId: "earlier-review", position: 1, role: "assistant",
        content: "Earlier IELTS check finished.", createdAt: "2026-01-20T00:00:00Z" }],
      nextCursor: null, retentionNotice: "", universityName: "Aston University",
    });
    if (url === "/api/import/history") return jsonResponse([]);
    if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", fetchMock);
  render(<ScrapingForTest initialReviewState={{ universityId: 7, jobId, courses: [] }} />);
  expect(await screen.findByText("All courses reviewed")).toBeTruthy();
  const zero = await screen.findByTestId("review-assistant-zero-pending");
  expect(await within(zero).findByText("All 149 rows were approved.")).toBeTruthy();
  expect(await within(zero).findByText("Earlier IELTS check finished.")).toBeTruthy();
  expect(screen.getAllByTestId("scrape-prompt-assistant")).toHaveLength(1);
  // Opening the chat performs reads only: no approvals, discovery or other mutations.
  expect(fetchMock.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
});

describe("English source gap filter", { timeout: 20_000 }, () => {
  it("shows the reason and never lets hidden rows enter bulk actions via select-all", async () => {
    const review = initialReview();
    const gapUrl = "https://www.aru.ac.uk/study/undergraduate/course-2";
    review.courses = review.courses.slice(0, 3).map((course, index) => ({
      ...course,
      scrapeWarnings: index === 1 ? [`english_source_gap:no_published_profile|${gapUrl}`] : [],
    })) as ScrapingInitialReviewState["courses"];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/scrape/staged/repair-job?view=summary") return jsonResponse({ courses: review.courses });
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));
    render(<ScrapingForTest initialReviewState={review} />);
    const user = userEvent.setup();
    expect(screen.getByTestId("english-source-gap-label-2").textContent).toContain("No published English profile");
    expect((screen.getByTestId("english-source-gap-url-2") as HTMLAnchorElement).href).toBe(gapUrl);
    for (const id of [1, 3]) {
      const box = screen.getByTestId(`checkbox-logical-course-${id}`) as HTMLInputElement;
      if (!box.checked) await user.click(box);
      expect(box.checked).toBe(true);
    }
    await user.click(screen.getByTestId("toggle-english-source-gap-filter"));
    // Hidden selections are dropped, and select-all covers only shown rows.
    expect(screen.queryByTestId("row-logical-course-1")).toBeNull();
    const selectAll = screen.getByTestId("checkbox-select-all-staged") as HTMLInputElement;
    if (selectAll.checked) await user.click(selectAll);
    expect((screen.getByTestId("checkbox-logical-course-2") as HTMLInputElement).checked).toBe(false);
    await user.click(selectAll);
    expect(selectAll.checked).toBe(true);
    expect((screen.getByTestId("checkbox-logical-course-2") as HTMLInputElement).checked).toBe(true);
    expect(screen.getByRole("button", { name: "Smart Fix (1)" })).toBeTruthy();
    await user.click(screen.getByTestId("toggle-english-source-gap-filter"));
    expect((screen.getByTestId("checkbox-logical-course-1") as HTMLInputElement).checked).toBe(false);
    expect((screen.getByTestId("checkbox-logical-course-3") as HTMLInputElement).checked).toBe(false);
  });
});
