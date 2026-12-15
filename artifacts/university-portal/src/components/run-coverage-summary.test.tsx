// @vitest-environment jsdom

import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { RunCoverageSummary, type RunCoverageReport } from "./run-coverage-summary";

vi.mock("@/context/auth", () => ({
  useAuth: () => ({ user: { id: 101 } }),
}));

vi.mock("@/components/can", () => ({
  Can: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useCan: () => ({ can: () => true }),
}));

import { ScrapingForTest, type ScrapingInitialReviewState } from "@/pages/scraping";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("RunCoverageSummary", () => {
  it("renders nothing when report is absent", () => {
    const { container } = render(<RunCoverageSummary report={null} />);
    expect(container.firstChild).toBeNull();
  });

  it("shows Pending percentage, 90% target met badge, counts, and top hold reasons sorted by count", () => {
    const report: RunCoverageReport = {
      found: 120,
      eligible: 100,
      pending: 92,
      held: 8,
      excluded: 20,
      pending_pct: 92.0,
      meets_90_pct_target: true,
      hold_reasons: {
        english_unconfirmed: 2,
        fee_unconfirmed: 5,
        intake_unconfirmed: 4,
        campus_unconfirmed: 3,
        duration_unconfirmed: 1,
        current_source_unconfirmed: 6,
      },
    };
    render(<RunCoverageSummary report={report} />);

    expect(screen.getByTestId("run-coverage-pending-pct").textContent).toBe("92.0% pending");
    expect(screen.getByTestId("run-coverage-target-badge").textContent).toContain("90% target met");
    expect(screen.getByTestId("run-coverage-counts").textContent).toContain("Found 120");
    expect(screen.getByTestId("run-coverage-counts").textContent).toContain("Held 8");

    const reasons = screen.getByTestId("run-coverage-hold-reasons");
    const reasonChips = reasons.querySelectorAll("[data-reason-code]");
    expect(Array.from(reasonChips).map((el) => el.getAttribute("data-reason-code"))).toEqual([
      "current_source_unconfirmed",
      "fee_unconfirmed",
      "intake_unconfirmed",
      "campus_unconfirmed",
      "english_unconfirmed",
    ]);
    expect(reasons.textContent).toContain("+1 more");
  });

  it("shows Below 90% target badge when meets_90_pct_target is false", () => {
    const report: RunCoverageReport = {
      found: 50,
      eligible: 40,
      pending: 30,
      held: 10,
      excluded: 10,
      pending_pct: 75.0,
      meets_90_pct_target: false,
      hold_reasons: { fee_unconfirmed: 7, english_unconfirmed: 3 },
    };
    render(<RunCoverageSummary report={report} />);

    expect(screen.getByTestId("run-coverage-pending-pct").textContent).toBe("75.0% pending");
    expect(screen.getByTestId("run-coverage-target-badge").textContent).toContain("Below 90% target");
    expect(within(screen.getByTestId("run-coverage-hold-reasons")).getByText("7")).toBeTruthy();
  });
});

describe("Scraping review header coverage integration", () => {
  it("renders coverage percentage, 90% target badge, and top hold reasons in the review header", async () => {
    const coverageReport: RunCoverageReport = {
      university_id: 7,
      catalogue_total: 80,
      found: 64,
      catalogue_gap_pct: 20.0,
      catalogue_gap_warning: true,
      eligible: 50,
      pending: 46,
      held: 4,
      excluded: 14,
      pending_pct: 92.0,
      meets_90_pct_target: true,
      hold_reasons: { fee_unconfirmed: 3, campus_unconfirmed: 1 },
    };
    const runBreakdown = [
      { jobId: "job_cov_review", label: "Current scrape", count: 30, status: "completed", isCurrentJob: true },
      { jobId: "job_air_rec1", label: "Recovery / retry", count: 10, status: "completed", isCurrentJob: false },
      { jobId: null, label: "Excel / manual import", count: 6, status: null, isCurrentJob: false },
    ];
    const initial: ScrapingInitialReviewState = {
      universityId: 7,
      jobId: "job_cov_review",
      coverageReport,
      courses: [
        {
          id: 1,
          scrapeJobId: "job_cov_review",
          universityId: 7,
          courseName: "Bachelor of Computer Science",
          category: "Computer Science",
          courseWebsite: "https://example.edu/cs",
          courseLocation: "Sydney",
          duration: 3,
          durationTerm: "Year",
          studyMode: "Full-time",
          degreeLevel: "Undergraduate",
          internationalFee: 38000,
          feeTerm: "Annual",
          currency: "AUD",
          ieltsOverall: 6.5,
          pteOverall: null,
          toeflOverall: null,
          cambridgeOverall: null,
          duolingoOverall: null,
          intakeMonths: "Feb, Jul",
          autoPublishStatus: "review",
          eligibilityStatus: "eligible",
          notes: null,
          completeness: 95,
          scrapeWarnings: [],
          status: "pending",
          createdAt: "2026-12-15T10:00:00Z",
          evidence: [],
        } as unknown as ScrapingInitialReviewState["courses"][number],
      ],
    };

    const jsonResponse = (body: unknown) =>
      new Response(JSON.stringify(body), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });

    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/scrape/staged/job_cov_review?view=summary&scope=university") {
        return jsonResponse({
          courses: initial.courses,
          lastScrape: {
            jobId: "job_cov_review",
            startedAt: "2026-12-15T10:00:00Z",
            completedAt: "2026-12-15T10:05:00Z",
            durationMs: 300000,
            totalFound: 64,
            staged: 46,
            skipped: 0,
            errors: 0,
            coverageReport,
          },
          coverageReport,
          scope: "university",
          universityPendingTotal: 46,
          runBreakdown,
        });
      }
      if (url === "/api/import/history") return jsonResponse([]);
      if (url.startsWith("/api/courses?")) return jsonResponse({ total: 0 });
      if (url.endsWith("/course-quality")) return jsonResponse({ courses: [] });
      if (url.startsWith("/api/scrape/staged/fix-jobs?")) return jsonResponse(null);
      return jsonResponse({});
    }));

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <ScrapingForTest initialReviewState={{ ...initial, coverageReport: null }} />
      </QueryClientProvider>,
    );

    expect(screen.queryByTestId("run-coverage-summary")).toBeNull();

    // Clicking Refresh invokes loadStagedCourses -> GET /api/scrape/staged/job_cov_review?view=summary&scope=university
    fireEvent.click(screen.getByTitle("Reload staged courses and refresh quality scores"));

    await waitFor(() => {
      expect(screen.getByTestId("run-coverage-summary")).toBeTruthy();
    });
    expect(screen.getByTestId("run-coverage-pending-pct").textContent).toBe("92.0% pending");
    expect(screen.getByTestId("run-coverage-target-badge").textContent).toContain("90% target met");
    expect(screen.getByTestId("run-coverage-counts").textContent).toContain("Catalogue 80");
    expect(screen.getByTestId("run-coverage-counts").textContent).toContain("Found 64");
    expect(screen.getByTestId("run-coverage-hold-reasons").textContent).toContain(
      "Tuition for this full-time on-campus option has not been confirmed",
    );
    expect(screen.getByTestId("review-run-breakdown").textContent).toContain("46 entries across 3 runs");
    expect(screen.getByTestId("review-run-breakdown-list").textContent).toContain("Excel / manual import");
  });
});
