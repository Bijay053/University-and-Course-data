// @vitest-environment jsdom

import React from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const permissionState = vi.hoisted(() => ({ canTriggerRepair: true }));
const cardAuth = vi.hoisted(() => ({ user: null as null | { id: number; email: string; name: string; role: string } }));
vi.mock("@/context/auth", () => ({
  useAuth: () => ({ user: cardAuth.user }),
}));
vi.mock("@/components/can", () => ({
  useCan: () => ({
    can: (permission: string) => permission === "scraping.trigger" && permissionState.canTriggerRepair,
    canAny: () => false,
  }),
}));

import {
  activeRepairFromStartConflict,
  liveScrapeStageLabel,
  repairStatusHasValidRuns,
  countSuspiciousSkipped,
  hasCompletedExtractionErrors,
  hasReviewableCourses,
  isAruOfficialScrapeUrl,
  isCategoryPageWarningStale,
  isConfigurationWaitingResponse,
  onlyKnownExcludedUrls,
  repairJobIdForTerminalState,
  runtimeProgressFromStatus,
  searchProviderAccessFailure,
  shouldOfferIdenticalContinuation,
  shouldShowAutomaticUrlRepair,
  shouldShowScrapeDiagnostics,
  ScrapeJobCard,
} from "./scrape-job-card";

afterEach(() => {
  cleanup();
  sessionStorage.clear();
  permissionState.canTriggerRepair = true;
  cardAuth.user = null;
  vi.unstubAllGlobals();
});

it("does not treat known Law online variants as campus course losses", () => {
  const online = "https://www.law.ac.uk/study/postgraduate/law/llm/online/";
  expect(onlyKnownExcludedUrls([online])).toBe(true);
  expect(onlyKnownExcludedUrls([online, online.replace("/online/", "/")])).toBe(false);
  expect(onlyKnownExcludedUrls([online.replace("www.law.ac.uk", "example.edu")])).toBe(false);
  expect(onlyKnownExcludedUrls([])).toBe(false);
});

it("classifies only truthful configuration gates as waiting", () => {
  expect(isConfigurationWaitingResponse(
    409,
    "Configuration is currently in progress. No scrape was started by this request.",
  )).toBe(true);
  expect(isConfigurationWaitingResponse(409, "A scrape is already running.")).toBe(false);
  expect(isConfigurationWaitingResponse(500, "Configuration failed. No scrape was started.")).toBe(false);
});

it("renders a configuring start response as waiting without auto-retrying", async () => {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    if (String(input) === "/api/scrape/start") {
      return new Response(JSON.stringify({
        detail:
          "Configuration is currently in progress. No scrape was started by this request. " +
          "Wait for configuration to finish, then try again.",
      }), {
        status: 409,
        headers: { "Content-Type": "application/json" },
      });
    }
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", fetchMock);

  render(React.createElement(ScrapeJobCard, {
    slotId: 2,
    slotIndex: 0,
    universities: [{
      id: 42,
      name: "Ulster University",
      scrapeUrl: "https://www.ulster.ac.uk/courses",
    }],
    defaultUniversityId: 42,
    onReviewReady: () => undefined,
  }));

  fireEvent.click(screen.getByRole("button", { name: "Start Scrape" }));

  expect(await screen.findByText(/Waiting for configuration/)).toBeTruthy();
  expect(screen.getByText(/No scrape was started by this request/)).toBeTruthy();
  const retryButton = screen.getByRole("button", { name: "Check and try again" });
  expect(screen.queryByText(/— Error/)).toBeNull();
  expect(sessionStorage.getItem("scrape_slot_2_startTime")).toBeNull();
  expect(fetchMock.mock.calls.filter(([input]) => String(input) === "/api/scrape/start")).toHaveLength(1);

  fireEvent.click(retryButton);
  await waitFor(() => {
    expect(fetchMock.mock.calls.filter(([input]) => String(input) === "/api/scrape/start")).toHaveLength(2);
  });
  expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/probe"))).toBe(false);
  expect(sessionStorage.getItem("scrape_slot_2_startTime")).toBeNull();
});

describe("full catalogue review-only mode", () => {
  it("recognizes only the existing ARU official scrape host", () => {
    expect(isAruOfficialScrapeUrl("https://www.aru.ac.uk/")).toBe(true);
    expect(isAruOfficialScrapeUrl("https://aru.ac.uk/")).toBe(false);
    expect(isAruOfficialScrapeUrl("https://www.example.edu/")).toBe(false);
    expect(isAruOfficialScrapeUrl("not a URL")).toBe(false);
  });

  it("offers ARU a fresh review-only discovery from needs_review without URL entry", async () => {
    sessionStorage.setItem("scrape_slot_23_jobId", "aru-repair-job");
    const repairSession = {
      session_id: "aru-repair-session",
      job_id: "aru-repair-job",
      status: "completed",
      attempts: [],
      current_attempt: 1,
      autonomous: {
        enabled: true,
        phase: "needs_review",
        reason: "Bounded sample could not establish the expected catalogue size.",
      },
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.startsWith("/api/scrape/status/aru-repair-job")) {
        return jsonResponse({
          status: "completed",
          universityId: 42,
          universityName: "Anglia Ruskin University",
          url: "https://www.aru.ac.uk/",
          totalFound: 50,
          imported: 50,
          skipped: 0,
          errors: 0,
          current: 50,
          provider_failure: {
            provider: "searchstax",
            http_status: 403,
            kind: "provider_access_denied",
          },
          logs: [],
        });
      }
      if (url === "/api/scrape/staged/aru-repair-job?view=summary&scope=university") return jsonResponse([]);
      if (url === "/api/scrape/jobs/aru-repair-job/diagnose") {
        return jsonResponse({
          ok: true,
          job_id: "aru-repair-job",
          university_id: 42,
          diagnosis: { summary: "Discovery needs review.", root_causes: [], recommended_actions: [] },
        });
      }
      if (url === "/api/scrape/jobs/aru-repair-job/ai-repair-status") return jsonResponse(repairSession);
      if (url === "/api/scrape/start" && init?.method === "POST") {
        return jsonResponse({ jobId: "aru-catalogue-review" });
      }
      if (url.startsWith("/api/scrape/status/aru-catalogue-review")) {
        return jsonResponse({ status: "completed", logs: [], imported: 0, reviewableCount: 0 });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    render(React.createElement(ScrapeJobCard, {
      slotId: 23,
      slotIndex: 0,
      universities: [{
        id: 42,
        name: "Anglia Ruskin University",
        scrapeUrl: "https://www.aru.ac.uk/",
      }],
      onReviewReady: () => undefined,
    }));

    await userEvent.click(await screen.findByRole("button", { name: /AI Scrape Diagnostics/ }));
    const reviewButton = await screen.findByRole("button", { name: "Review full known catalogue" });
    expect(screen.getByText(/cannot certify full coverage or run automatic repair/i)).toBeTruthy();
    expect(screen.getByText(/nothing is published or removed/i)).toBeTruthy();

    await userEvent.click(screen.getByTestId("button-report-courses"));
    expect(screen.queryByTestId("report-prefill-course")).toBeNull();
    await userEvent.click(screen.getByTestId("button-report-courses"));

    await userEvent.click(reviewButton);
    await waitFor(() => {
      expect(fetchMock.mock.calls.some(([input]) => String(input) === "/api/scrape/start")).toBe(true);
    });
    const startCall = fetchMock.mock.calls.find(([input]) => String(input) === "/api/scrape/start");
    const payload = JSON.parse(String(startCall?.[1]?.body));
    expect(payload).toMatchObject({
      url: "https://www.aru.ac.uk/",
      universityId: 42,
      fullCatalogueReviewOnly: true,
      fastMode: false,
    });
  });

  it("posts a strict true flag and disables fast mode", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/scrape/start") {
        return new Response(JSON.stringify({ detail: "Not started in this test." }), {
          status: 422,
          headers: { "Content-Type": "application/json" },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    render(React.createElement(ScrapeJobCard, {
      slotId: 20,
      slotIndex: 0,
      universities: [{
        id: 42,
        name: "Test University",
        scrapeUrl: "https://example.edu/courses",
      }],
      defaultUniversityId: 42,
      onReviewReady: () => undefined,
    }));

    await userEvent.click(screen.getByRole("button", { name: "Advanced" }));
    const reviewOnly = screen.getByRole("checkbox", { name: /Full catalogue review only/ });
    await userEvent.click(reviewOnly);

    expect(screen.getByRole("checkbox", { name: "Fast mode" }).hasAttribute("disabled")).toBe(true);
    expect(screen.getByText(/preserves existing reviews and all pending and published courses/i)).toBeTruthy();

    await userEvent.click(screen.getByRole("button", { name: "Start Scrape" }));
    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/scrape/start",
        expect.objectContaining({ method: "POST" }),
      );
    });
    const startCall = fetchMock.mock.calls.find(([input]) => String(input) === "/api/scrape/start");
    const payload = JSON.parse(String(startCall?.[1]?.body));
    expect(payload.fullCatalogueReviewOnly).toBe(true);
    expect(payload.fastMode).toBeUndefined();
  });

  it("sends false by default without changing ordinary scrape behavior", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input) === "/api/scrape/start") {
        return new Response(JSON.stringify({ detail: "Not started in this test." }), {
          status: 422,
          headers: { "Content-Type": "application/json" },
        });
      }
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    render(React.createElement(ScrapeJobCard, {
      slotId: 21,
      slotIndex: 0,
      universities: [{
        id: 42,
        name: "Test University",
        scrapeUrl: "https://example.edu/courses",
      }],
      defaultUniversityId: 42,
      onReviewReady: () => undefined,
    }));

    await userEvent.click(screen.getByRole("button", { name: "Start Scrape" }));
    await waitFor(() => {
      expect(fetchMock.mock.calls.some(([input]) => String(input) === "/api/scrape/start")).toBe(true);
    });
    const startCall = fetchMock.mock.calls.find(([input]) => String(input) === "/api/scrape/start");
    const payload = JSON.parse(String(startCall?.[1]?.body));
    expect(payload.fullCatalogueReviewOnly).toBe(false);
  });

  it("shows the mode when restored from job metadata", async () => {
    sessionStorage.setItem("scrape_slot_22_jobId", "review-only-job");
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith("/api/scrape/status/review-only-job")) {
        return jsonResponse({
          status: "failed",
          universityName: "Test University",
          fullCatalogueReviewOnly: true,
          fastMode: false,
          logs: [],
        });
      }
      if (url.includes("/ai-repair-status")) return jsonResponse({ status: "not_started" });
      if (url.includes("/staged/")) return jsonResponse([]);
      return jsonResponse({});
    });
    vi.stubGlobal("fetch", fetchMock);

    render(React.createElement(ScrapeJobCard, {
      slotId: 22,
      slotIndex: 0,
      universities: [{ id: 42, name: "Test University" }],
      onReviewReady: () => undefined,
    }));

    expect(await screen.findByText("Full catalogue review only")).toBeTruthy();
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) =>
      String(input) === "/api/scrape/staged/review-only-job?view=summary&scope=university")).toBe(true));
    expect(fetchMock.mock.calls.some(([input]) =>
      String(input) === "/api/scrape/staged/review-only-job")).toBe(false);
  });
});

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

async function renderCompletedCard(errors: number, diagnosis?: unknown, repairSession?: unknown): Promise<HTMLElement> {
  sessionStorage.setItem("scrape_slot_1_jobId", "job-complete");
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.startsWith("/api/scrape/status/job-complete")) {
      return jsonResponse({
        status: "completed",
        universityId: 7,
        universityName: "Test University",
        totalFound: 100,
        imported: 100 - errors,
        skipped: 0,
        errors,
        current: 100,
        logs: [],
      });
    }
    if (url === "/api/scrape/staged/job-complete?view=summary&scope=university") return jsonResponse([]);
    if (url === "/api/scrape/jobs/job-complete/diagnose" && diagnosis) return jsonResponse(diagnosis);
    if (url.includes("/ai-repair-status")) return jsonResponse(repairSession ?? { status: "not_started" });
    return jsonResponse({});
  }));

  render(React.createElement(ScrapeJobCard, {
    slotId: 1,
    slotIndex: 0,
    universities: [{ id: 7, name: "Test University" }],
    onReviewReady: () => undefined,
  }));

  return waitFor(() => {
    const card = screen.getByText("Errors").closest(".rounded-xl");
    expect(card).not.toBeNull();
    return card as HTMLElement;
  });
}

it("turns a selector recommendation into a course report action", async () => {
  await renderCompletedCard(1, {
    ok: true, job_id: "job-complete", university_id: 7,
    diagnosis: {
      summary: "Course locations are missing.",
      root_causes: [],
      recommended_actions: [{
        action: "Check the missing location rule",
        detail: "Adjust the location field selector in the Recipe Editor.",
        auto_fixable: false, fix_type: "recipe_fix",
      }],
      discovery_verdict: "ok", location_verdict: "missing",
    },
  });
  await userEvent.click(screen.getByRole("button", { name: /AI Scrape Diagnostics/ }));
  const reportAction = await screen.findByRole("button", { name: "Report official course URL" });
  expect(screen.queryByText(/location field selector/)).toBeNull();
  await userEvent.click(reportAction);
  expect(await screen.findByTestId("input-report-urls")).toBeTruthy();
});

it("lets a blocked historical repair run retry with current checks", async () => {
  await renderCompletedCard(1, {
    ok: true, job_id: "job-complete", university_id: 7,
    diagnosis: { summary: "Course locations are missing.", root_causes: [], recommended_actions: [] },
  }, {
    session_id: "previous-run", job_id: "job-complete", status: "failed",
    attempts: [], current_attempt: 0,
    autonomous: { enabled: true, phase: "blocked", reason: "No course page recognized" },
    live_probe: { status: "needs_review", pages_checked: 6, course_pages: 0, samples: [] },
  });
  await userEvent.click(screen.getByRole("button", { name: /AI Scrape Diagnostics/ }));
  const retry = await screen.findByRole("button", { name: "Retry automatic repair" });
  const optionalCourseUrl = screen.getByRole("button", { name: "I already have a course URL (optional)" });
  await userEvent.click(optionalCourseUrl);
  expect(await screen.findByTestId("input-report-urls")).toBeTruthy();

  await userEvent.click(retry);
  await waitFor(() => {
    expect(vi.mocked(fetch)).toHaveBeenCalledWith(
      "/api/scrape/jobs/job-complete/ai-repair",
      expect.objectContaining({ method: "POST" }),
    );
  });
});

it("labels hydrated terminal evidence as a saved result with its timestamp", async () => {
  await renderCompletedCard(1, {
    ok: true, job_id: "job-complete", university_id: 7,
    diagnosis: { summary: "Course locations are missing.", root_causes: [], recommended_actions: [] },
  }, {
    session_id: "saved-run", job_id: "job-complete", status: "failed",
    attempts: [], current_attempt: 0,
    started_at: "2024-09-24T12:55:00.000Z",
    completed_at: "2024-09-24T13:01:00.000Z",
    error: "The saved repair failed.",
  });

  await userEvent.click(screen.getByRole("button", { name: /AI Scrape Diagnostics/ }));

  expect(await screen.findByText(/Saved repair result · .*2024/)).toBeTruthy();
  expect(screen.getAllByText("The saved repair failed.").length).toBeGreaterThan(0);
});

it.each(["stored", "omitted", "null"])(
  "renders the sparse failed production audit with %s attempt arrays without hiding its error",
  async (shape) => {
    const error = "'NoneType' object has no attribute 'get'";
    // Actual early-failure audit shape: no rescued_sample, simulation counts,
    // cost, or quality results were persisted before snapshot validation failed.
    const attempt = {
      attempt_number: 1, phase: "extraction", outcome: "failed",
      diagnosis: "The international-fee extractor is selecting a recurring £2,070 payment amount.",
      root_cause: "fees", confidence: 95,
      explanation: "Select the full international tuition before any optional bursary.",
      patches_proposed: [{
        section: "recipe", field: "extraction_rules.international_fee",
        new_value: { css: "tr, li", confidence: .95 },
      }],
      patch_applied_ok: false, patch_error: error,
      rollback_status: "unchanged", extraction_validation: null,
      ...(shape === "stored"
        ? { patches_applied: [], validation_errors: [error] }
        : shape === "null"
          ? { patches_applied: null, validation_errors: null, rescued_sample: null, recipe_patch_applied: null }
          : {}),
    };
    await renderCompletedCard(3, {
      ok: true, job_id: "job-complete", university_id: 7,
      diagnosis: { summary: "Critical fee failures.", root_causes: [], recommended_actions: [] },
    }, {
      session_id: "89f1f65c-600d-4030-a171-2e68a3976afb",
      job_id: "job-complete", status: "failed", current_attempt: 1,
      started_at: "2026-09-24T09:11:08.705128+00:00",
      completed_at: "2026-09-24T09:11:28.000000+00:00",
      attempts: [attempt],
      error: "Accepted live validation is required; no scrape launched.",
      autonomous: {
        enabled: true, phase: "blocked",
        reason: "Accepted live validation is required; no scrape launched.",
      },
      live_probe: { status: "accepted", accepted: true, pages_checked: 6, course_pages: 4, samples: [] },
    });
    await userEvent.click(screen.getByRole("button", { name: /AI Scrape Diagnostics/ }));
    expect(await screen.findByRole("button", { name: "One-click AI repair" })).toBeTruthy();
    expect(screen.getByText(attempt.diagnosis)).toBeTruthy();
    expect(screen.getAllByText((content) => content.includes(error)).length).toBeGreaterThan(0);
    expect(screen.getByText(/Rollback status: config unchanged/)).toBeTruthy();
    expect(screen.queryByText("Verified")).toBeNull();
    expect(vi.mocked(fetch).mock.calls.some(([url, init]) =>
      String(url).endsWith("/ai-repair") && init?.method === "POST"
    )).toBe(false);
  },
);

it("keeps a newly returned retry selected when older hydration finishes later", async () => {
  sessionStorage.setItem("scrape_slot_12_jobId", "job-race");
  let resolveHydration!: (response: Response) => void;
  const hydration = new Promise<Response>(resolve => { resolveHydration = resolve; });
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.startsWith("/api/scrape/status/job-race")) {
      return jsonResponse({
        status: "completed",
        universityId: 7,
        universityName: "Test University",
        totalFound: 10,
        imported: 9,
        skipped: 0,
        errors: 1,
        current: 10,
        logs: [],
      });
    }
    if (url === "/api/scrape/staged/job-race?view=summary&scope=university") return jsonResponse([]);
    if (url === "/api/scrape/jobs/job-race/diagnose") {
      return jsonResponse({
        ok: true,
        job_id: "job-race",
        university_id: 7,
        diagnosis: { summary: "One extraction failed.", root_causes: [], recommended_actions: [] },
      });
    }
    if (url === "/api/scrape/jobs/job-race/ai-repair-status") return hydration;
    if (url === "/api/scrape/jobs/job-race/ai-repair" && init?.method === "POST") {
      return jsonResponse({
        session_id: "new-retry",
        job_id: "job-race",
        status: "queued",
        attempts: [],
        current_attempt: 0,
        started_at: "2024-09-25T09:00:00.000Z",
      });
    }
    return jsonResponse({});
  });
  vi.stubGlobal("fetch", fetchMock);

  render(React.createElement(ScrapeJobCard, {
    slotId: 12,
    slotIndex: 0,
    universities: [{ id: 7, name: "Test University" }],
    onReviewReady: () => undefined,
  }));

  await userEvent.click(await screen.findByRole("button", { name: /AI Scrape Diagnostics/ }));
  await userEvent.click(await screen.findByRole("button", { name: "One-click AI repair" }));

  expect(await screen.findByText(/AI repair agent is queued/)).toBeTruthy();
  resolveHydration(jsonResponse({
    session_id: "old-failed",
    job_id: "job-race",
    status: "failed",
    attempts: [],
    current_attempt: 3,
    started_at: "2024-09-24T12:55:00.000Z",
    completed_at: "2024-09-24T13:01:00.000Z",
    error: "Old failure must not replace the retry.",
  }));

  await waitFor(() => {
    expect(screen.getByText(/AI repair agent is queued/)).toBeTruthy();
    expect(screen.queryByText(/Old failure must not replace/)).toBeNull();
  });
});

async function renderFailedFilterCollapseCard(kept = 0): Promise<void> {
  sessionStorage.setItem("scrape_slot_1_jobId", "job-filter-collapse");
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.startsWith("/api/scrape/status/job-filter-collapse")) {
      return jsonResponse({
        status: kept ? "completed" : "failed",
        universityId: 75,
        universityName: "Canterbury Christ Church University (CCCU)",
        totalFound: kept || 55,
        imported: kept ? 88 : 0,
        skipped: 0,
        errors: 0,
        current: 0,
        total: 55,
        logs: [{
          event: "warning",
          kind: "extract_allow_url_filter",
          message: "URL filter dropped 55 / 55 URLs (100%)",
          drop_pct: kept ? 92 : 100,
          dropped: kept ? 1009 : 55,
          kept,
          dropped_sample: ["/study-here/courses/accounting-and-finance"],
        }],
      });
    }
    if (url === "/api/scrape/staged/job-filter-collapse?view=summary&scope=university") return jsonResponse([]);
    if (url === "/api/scrape/jobs/job-filter-collapse/assistant") {
      return jsonResponse({ threadId: null, status: "idle", phase: "", error: null, messages: [] });
    }
    if (url.includes("/auto-repair-candidates")) return jsonResponse({ ok: true, candidates: [] });
    if (url.includes("/ai-repair-status")) return jsonResponse({ status: "not_started" });
    return jsonResponse({});
  }));

  render(React.createElement(ScrapeJobCard, {
    slotId: 1,
    slotIndex: 0,
    universities: [{ id: 75, name: "Canterbury Christ Church University (CCCU)" }],
    onReviewReady: () => undefined,
  }));

  await waitFor(() => {
    if (kept) {
      expect(screen.getByText(/URL filter excluded/)).toBeTruthy();
    } else {
      expect(screen.getByRole("button", { name: "Run automatic repair" })).toBeTruthy();
    }
  });
}

it("keeps a usable job-scoped assistant on a failed zero-course URL-filter run", async () => {
  cardAuth.user = { id: 1, email: "staff@example.test", name: "Staff", role: "staff" };
  await renderFailedFilterCollapseCard();
  const prompt = await screen.findByRole("textbox", { name: "Message the scrape assistant" });
  expect(prompt.id).toBe("assistant-prompt-job-filter-collapse");
  const fetchMock = vi.mocked(globalThis.fetch);
  fetchMock.mockClear();
  fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input) === "/api/scrape/jobs/job-filter-collapse/assistant") {
      return jsonResponse({
        threadId: "failed-run-chat", status: "ready", turnId: "diagnose-filter",
        events: [], actions: [],
        messages: init?.method === "POST"
          ? [{ role: "assistant", content: "The URL allow rules excluded all candidates; no courses were changed.", createdAt: "2026-11-12T00:00:00Z" }]
          : [],
      });
    }
    return jsonResponse({});
  });
  fireEvent.change(prompt, { target: { value: "Diagnose this filter failure and prepare a safe repair" } });
  fireEvent.click(screen.getByTestId("button-assistant-submit"));
  await screen.findByText("The URL allow rules excluded all candidates; no courses were changed.");
  const posts = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
  expect(posts).toHaveLength(1);
  expect(posts[0][0]).toBe("/api/scrape/jobs/job-filter-collapse/assistant");
  expect(JSON.parse(String(posts[0][1]?.body)).prompt).toBe("Diagnose this filter failure and prepare a safe repair");
  expect(posts.some(([url]) => /\/(start|ai-repair)$/.test(String(url)))).toBe(false);
});

describe("runtimeProgressFromStatus", () => {
  it("rejects empty or incomplete repair snapshots instead of rendering missing attempts", () => {
    expect(repairStatusHasValidRuns({})).toBe(false);
    expect(repairStatusHasValidRuns({session_id:"s",job_id:"j",status:"running"})).toBe(false);
    expect(repairStatusHasValidRuns({session_id:"s",job_id:"j",status:"running",attempts:[]})).toBe(true);
  });
  it("shows preparation and checkpoint phases without pretending courses were processed", () => {
    expect(liveScrapeStageLabel([{phase:"extract"},{phase:"prepare"}])).toBe("Preparing course options…");
    expect(liveScrapeStageLabel([{phase:"prepare"},{phase:"resume_check"}])).toBe("Checking saved course progress…");
    expect(liveScrapeStageLabel([{phase:"prepare"},{phase:"extract"}])).toBe("Processing courses…");
  });

  it("uses the persisted processed/total values from every status poll", () => {
    expect(runtimeProgressFromStatus({
      current: 17,
      total: 40,
      totalFound: 40,
    })).toEqual({ current: 17, total: 40 });
  });

  it("supports resumed jobs and clamps stale counters to the catalogue total", () => {
    expect(runtimeProgressFromStatus({
      current: 257,
      totalFound: 409,
    })).toEqual({ current: 257, total: 409 });
    expect(runtimeProgressFromStatus({
      current: 411,
      totalFound: 409,
    })).toEqual({ current: 409, total: 409 });
  });
});

it("does not label unverified filtered links as lost valid courses", async () => {
  await renderFailedFilterCollapseCard(94);
  expect(screen.getByText("URL filter excluded 92% of discovered links")).toBeTruthy();
  expect(screen.getByText(/this count does not establish missing courses/)).toBeTruthy();
  expect(screen.queryByText(/valid course pages may have been dropped/)).toBeNull();
});

describe("isCategoryPageWarningStale", () => {
  it("drops a warning from an obsolete 14-link candidate set when the job has 182 URLs", () => {
    expect(isCategoryPageWarningStale(14, 182)).toBe(true);
  });

  it("keeps a warning that describes the current job total", () => {
    expect(isCategoryPageWarningStale(14, 14)).toBe(false);
  });
});

describe("countSuspiciousSkipped", () => {
  it("excludes intentional audience-policy rejections", () => {
    expect(countSuspiciousSkipped(208, {
      online_only: 179,
      category_landing_page_missing_degree_qualifier: 27,
      other: 2,
    })).toBe(29);
  });

  it("classifies the legacy prefixed keys emitted by production jobs", () => {
    expect(countSuspiciousSkipped(208, {
      "rejected:_online_only": 181,
      "rejected:_category_landing_page_missing_": 27,
    })).toBe(27);
  });

  it("keeps the conservative legacy total when reason details are unavailable", () => {
    expect(countSuspiciousSkipped(208)).toBe(208);
  });

  it("never returns a negative count when reason totals drift", () => {
    expect(countSuspiciousSkipped(5, { online_only: 7 })).toBe(0);
  });

  it("does not offer recovery for SIT policy, stale-panel, and alias skips", () => {
    expect(countSuspiciousSkipped(259, {
      online_only: 101,
      not_listed_in_international_fee_schedule: 74,
      sit_course_panel_missing: 40,
      duplicate_url_in_job: 34,
      domestic_only: 10,
    })).toBe(0);
  });
});

describe("hasReviewableCourses", () => {
  it("keeps review visible when a zero-stage continuation inherits parent rows", () => {
    expect(hasReviewableCourses({ imported: 0 }, 101)).toBe(true);
  });

  it("uses the cumulative status count while the pending count loads", () => {
    expect(hasReviewableCourses({ imported: 101 }, null)).toBe(true);
  });

  it("hides review only after the chain has no pending rows", () => {
    expect(hasReviewableCourses({ imported: 101 }, 0)).toBe(false);
  });
});

describe("hasCompletedExtractionErrors", () => {
  it("does not treat lifecycle completion with extraction errors as an all-clear", () => {
    expect(hasCompletedExtractionErrors("done", { errors: 82 })).toBe(true);
  });

  it("does not warn before completion or for a clean completed run", () => {
    expect(hasCompletedExtractionErrors("running", { errors: 82 })).toBe(false);
    expect(hasCompletedExtractionErrors("done", { errors: 0 })).toBe(false);
  });
});

describe("completed ScrapeJobCard quality state", () => {
  it("always offers self-service recovery after a scrape completes", async () => {
    await renderCompletedCard(0);

    expect(
      screen.getByRole("button", { name: "Report missing or incorrect courses" }),
    ).toBeTruthy();
  });

  it("renders a warning rather than a green success header when extraction errors remain", async () => {
    const card = await renderCompletedCard(82);

    expect(screen.getByText("Test University — Completed with errors")).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toContain(
      "Completed with extraction errors — quality is not all clear",
    );
    expect(screen.getByRole("alert").textContent).toContain("82 candidates failed extraction");
    const header = screen.getByText("Test University — Completed with errors").closest(".border-b");
    expect(header?.className).toContain("bg-amber-50");
    expect(header?.className).not.toContain("bg-green-50");
    expect(card.textContent).not.toContain("Test University — Done");
  });

  it("keeps the usual completed state when no extraction errors remain", async () => {
    await renderCompletedCard(0);

    expect(screen.getByText("Test University")).toBeTruthy();
    expect(screen.queryByText(/quality is not all clear/i)).toBeNull();
    const header = screen.getByText("Test University").closest(".border-b");
    expect(header?.className).toContain("bg-green-50");
    expect(header?.className).not.toContain("bg-amber-50");
  });
});

describe("failed URL-filter repair action", () => {
  it("renders after reload when only the active job identity is restored", async () => {
    await renderFailedFilterCollapseCard();
  });
});

describe("shouldOfferIdenticalContinuation", () => {
  const base = {
    completedJobId: "job_child",
    errors: 79,
    unresolvedCount: 79,
    isContinuation: false,
    browserRescueAttempted: false,
    browserRescueWasBlocked: false,
  };

  it("offers one bounded continuation for a completed original run", () => {
    expect(shouldOfferIdenticalContinuation(base)).toBe(true);
  });

  it("does not offer the same continuation again for a child run after reload", () => {
    expect(shouldOfferIdenticalContinuation({
      ...base,
      isContinuation: true,
    })).toBe(false);
  });

  it("does not use raw errors as retry eligibility when no URLs remain retryable", () => {
    expect(shouldOfferIdenticalContinuation({
      ...base,
      unresolvedCount: 0,
    })).toBe(false);
  });
});

describe("shouldShowAutomaticUrlRepair", () => {
  it("shows one-click repair for a completed high-drop job without requiring preloaded candidates", () => {
    expect(shouldShowAutomaticUrlRepair("job_123", "high_drop_rate")).toBe(true);
  });

  it("does not offer URL-filter repair without a completed job or for category-page diagnosis", () => {
    expect(shouldShowAutomaticUrlRepair(null, "high_drop_rate")).toBe(false);
    expect(shouldShowAutomaticUrlRepair("job_123", "category_pages")).toBe(false);
  });
});

describe("repairJobIdForTerminalState", () => {
  it("uses the persisted active job after a failed card reload", () => {
    expect(repairJobIdForTerminalState(null, "job_failed", "error")).toBe("job_failed");
  });

  it("prefers the completed job identity and does not expose running jobs", () => {
    expect(repairJobIdForTerminalState("job_complete", "job_old", "done")).toBe("job_complete");
    expect(repairJobIdForTerminalState(null, "job_running", "running")).toBeNull();
  });
});

describe("shouldShowScrapeDiagnostics", () => {
  it("keeps diagnostics available when a filter-collapse job ends in error", () => {
    expect(shouldShowScrapeDiagnostics("job_filter_collapse", "error")).toBe(true);
  });

  it("does not expose terminal diagnostics while a job is still running", () => {
    expect(shouldShowScrapeDiagnostics("job_running", "extract")).toBe(false);
    expect(shouldShowScrapeDiagnostics(null, "error")).toBe(false);
  });
});

describe("activeRepairFromStartConflict", () => {
  it("returns the existing repair owner so polling can attach to it", () => {
    expect(activeRepairFromStartConflict({
      detail: "already running",
      active_repair: {
        job_id: "job_owner",
        session_id: "repair_123",
        status: "running",
      },
    })).toEqual({
      jobId: "job_owner",
      sessionId: "repair_123",
      status: "running",
    });
  });

  it("rejects conflicts that do not identify an attachable session", () => {
    expect(activeRepairFromStartConflict({ detail: "already running" })).toBeNull();
    expect(activeRepairFromStartConflict({
      active_repair: { job_id: "job_owner", session_id: "" },
    })).toBeNull();
  });
});

describe("SearchStax provider discovery recovery", () => {
  it("recognizes only a structured SearchStax access denial or narrow historical correlation", () => {
    expect(searchProviderAccessFailure({
      provider: "searchstax",
      http_status: 401,
      kind: "provider_access_denied",
      message: "Course search unavailable",
    })).toMatchObject({ provider: "searchstax", http_status: 401 });
    expect(searchProviderAccessFailure(null, [{
      kind: "discovery",
      message: "SearchStax HTTP 401 unauthorized",
    }])).toMatchObject({ kind: "provider_access_denied" });
    expect(searchProviderAccessFailure({
      provider: "searchstax",
      http_status: 403,
      kind: "provider_access_denied",
      message: "Course search unavailable",
    })).toMatchObject({ provider: "searchstax", http_status: 403 });
    expect(searchProviderAccessFailure(null, [{
      kind: "discovery",
      message: "SearchStax HTTP 403 Forbidden",
    }])).toMatchObject({ kind: "provider_access_denied", http_status: 403 });
    expect(searchProviderAccessFailure(null, [{
      kind: "discovery",
      message: "Official catalogue returned HTTP 401",
    }])).toBeNull();
    expect(searchProviderAccessFailure(null, [{
      kind: "discovery",
      message: "SearchStax found 42 courses",
    }])).toBeNull();
  });

  it("offers repair on a rehydrated failed zero-course job and posts the original job id", async () => {
    sessionStorage.setItem("scrape_slot_9_jobId", "leeds-trinity-original");
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.startsWith("/api/scrape/status/leeds-trinity-original")) {
        return jsonResponse({
          status: "failed",
          universityId: 401,
          universityName: "Leeds Trinity University",
          url: "https://www.leedstrinity.ac.uk/courses/",
          totalFound: 0,
          imported: 0,
          skipped: 0,
          errors: 0,
          logs: [{
            event: "error",
            message: "SearchStax HTTP 401 unauthorized at https://search.example.invalid/?api_key=secret",
          }],
          provider_failure: {
            provider: "searchstax",
            http_status: 401,
            kind: "provider_access_denied",
            message: "Course search unavailable",
          },
        });
      }
      if (url === "/api/scrape/staged/leeds-trinity-original?view=summary&scope=university") return jsonResponse([]);
      if (url === "/api/scrape/jobs/leeds-trinity-original/ai-repair-status") {
        return jsonResponse({ status: "not_started" });
      }
      if (url === "/api/scrape/jobs/leeds-trinity-original/ai-repair" && init?.method === "POST") {
        return jsonResponse({
          session_id: "repair-leeds",
          job_id: "leeds-trinity-original",
          status: "queued",
          autonomous: {
            enabled: true,
            phase: "queued",
            discovery_repair: { status: "queued" },
          },
        });
      }
      return jsonResponse({ reports: [], source_exclusions: {} });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(React.createElement(ScrapeJobCard, {
      slotId: 9,
      slotIndex: 0,
      universities: [{ id: 401, name: "Leeds Trinity University" }],
      onReviewReady: () => undefined,
    }));

    const repair = await screen.findByRole("button", { name: "Repair discovery and retry" });
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(screen.getByText(/course search is unavailable/i)).toBeTruthy();
    expect(screen.queryByText(/api_key=secret/i)).toBeNull();
    await userEvent.click(repair);
    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/scrape/jobs/leeds-trinity-original/ai-repair",
        expect.objectContaining({ method: "POST", credentials: "include" }),
      );
    });
    expect(await screen.findByText("Trying official alternatives…")).toBeTruthy();
  });

  it("does not expose the repair trigger without scraping.trigger permission", async () => {
    permissionState.canTriggerRepair = false;
    sessionStorage.setItem("scrape_slot_10_jobId", "provider-denied-job");
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith("/api/scrape/status/provider-denied-job")) {
        return jsonResponse({
          status: "failed",
          universityName: "Leeds Trinity University",
          totalFound: 0,
          provider_failure: {
            provider: "searchstax",
            http_status: 401,
            kind: "provider_access_denied",
          },
        });
      }
      if (url.includes("/ai-repair-status")) return jsonResponse({ status: "not_started" });
      if (url.includes("/staged/")) return jsonResponse([]);
      return jsonResponse({ reports: [], source_exclusions: {} });
    }));

    render(React.createElement(ScrapeJobCard, {
      slotId: 10,
      slotIndex: 0,
      universities: [],
      onReviewReady: () => undefined,
    }));

    expect(await screen.findByTestId("text-repair-permission-required")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /repair discovery and retry/i })).toBeNull();
  });

  it("opens the existing report with the official catalogue URL when automatic repair is blocked", async () => {
    sessionStorage.setItem("scrape_slot_11_jobId", "provider-blocked-job");
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.startsWith("/api/scrape/status/provider-blocked-job")) {
        return jsonResponse({
          status: "failed",
          universityName: "Leeds Trinity University",
          url: "https://www.leedstrinity.ac.uk/courses/",
          totalFound: 0,
          provider_failure: {
            provider: "searchstax",
            http_status: 401,
            kind: "provider_access_denied",
          },
        });
      }
      if (url.endsWith("/ai-repair-status")) {
        return jsonResponse({
          session_id: "blocked-repair",
          job_id: "provider-blocked-job",
          status: "completed",
          current_attempt: 1,
          attempts: [],
          final_verdict: null,
          uni_name: "Leeds Trinity University",
          started_at: null,
          completed_at: null,
          error: null,
          autonomous: {
            enabled: true,
            phase: "blocked",
            discovery_repair: {
              status: "blocked",
              strategy: "official_sitemap",
              candidate_count: 144,
              verified_course_count: 2,
              next_action: "report_official_url",
            },
          },
        });
      }
      if (url.includes("/staged/")) return jsonResponse([]);
      return jsonResponse({ reports: [], source_exclusions: {} });
    }));

    render(React.createElement(ScrapeJobCard, {
      slotId: 11,
      slotIndex: 0,
      universities: [],
      onReviewReady: () => undefined,
    }));

    const report = await screen.findByRole("button", { name: "Report official catalogue or course URL" });
    await userEvent.click(report);
    const urlInput = await screen.findByTestId("input-report-urls") as HTMLTextAreaElement;
    expect(urlInput.value).toBe("https://www.leedstrinity.ac.uk/courses/");
  });

  it("syncs running elapsed time from server startedAt instead of showing (0s)", async () => {
    const started12mAgo = new Date(Date.now() - 12 * 60 * 1000 - 15 * 1000).toISOString();
    sessionStorage.setItem("scrape_slot_15_jobId", "running-elapsed-job");
    // Simulate stale/reset client startTime (Date.now()) that previously caused (0s)
    sessionStorage.setItem("scrape_slot_15_startTime", String(Date.now()));
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/scrape/status/running-elapsed-job")) {
        return jsonResponse({
          status: "running",
          universityId: 101,
          universityName: "Coventry University",
          url: "https://www.coventry.ac.uk/course-structure",
          startedAt: started12mAgo,
          current: 336,
          total: 478,
          logs: [{ event: "progress", current: 336, total: 478 }],
          logIndex: 1,
        });
      }
      return jsonResponse({});
    }));

    render(React.createElement(ScrapeJobCard, {
      slotId: 15,
      slotIndex: 0,
      universities: [],
      onReviewReady: () => undefined,
    }));

    expect(await screen.findByText(/\(12m 1[4-9]s\)/)).toBeTruthy();
  });

  it("attaches a running server job via initialJobId in a fresh browser with empty sessionStorage", async () => {
    const started8mAgo = new Date(Date.now() - 8 * 60 * 1000 - 5 * 1000).toISOString();
    expect(sessionStorage.getItem("scrape_slot_16_jobId")).toBeNull();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/scrape/status/cross-browser-job")) {
        return jsonResponse({
          status: "running",
          universityId: 202,
          universityName: "University of West London",
          url: "https://www.uwl.ac.uk/courses",
          startedAt: started8mAgo,
          current: 194,
          total: 336,
          logs: [{ event: "progress", current: 194, total: 336 }],
          logIndex: 1,
        });
      }
      return jsonResponse({});
    }));

    render(React.createElement(ScrapeJobCard, {
      slotId: 16,
      slotIndex: 0,
      universities: [],
      initialJobId: "cross-browser-job",
      initialStartedAt: started8mAgo,
      onReviewReady: () => undefined,
    }));

    expect(await screen.findByText("University of West London")).toBeTruthy();
    expect(await screen.findByText(/\(8m 0?[4-9]s\)/)).toBeTruthy();
    expect(sessionStorage.getItem("scrape_slot_16_jobId")).toBe("cross-browser-job");
  });

  it("computes consistent remaining ETA from server log createdAt across reconnecting browsers", async () => {
    const nowMs = Date.now();
    const jobStartedIso = new Date(nowMs - 8 * 60 * 1000).toISOString();
    // Extraction started 5m ago (100 of 400 done -> 300 left -> ~15m left)
    const firstExtractIso = new Date(nowMs - 5 * 60 * 1000).toISOString();
    const latestProgressIso = new Date(nowMs - 2 * 1000).toISOString();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/scrape/status/eta-sync-job")) {
        return jsonResponse({
          status: "running",
          universityId: 101,
          universityName: "Coventry University",
          url: "https://www.coventry.ac.uk/course-structure",
          startedAt: jobStartedIso,
          current: 100,
          total: 400,
          logs: [
            { event: "progress", current: 1, total: 400, createdAt: firstExtractIso },
            { event: "progress", current: 100, total: 400, createdAt: latestProgressIso },
          ],
          logIndex: 2,
        });
      }
      return jsonResponse({});
    }));

    render(React.createElement(ScrapeJobCard, {
      slotId: 17,
      slotIndex: 0,
      universities: [],
      initialJobId: "eta-sync-job",
      initialStartedAt: jobStartedIso,
      onReviewReady: () => undefined,
    }));

    // Must show ~15m left (derived from server firstExtractIso), NOT ~0s left from local Date.now()
    expect(await screen.findByText(/~1[45]m \d+s left/)).toBeTruthy();
  });
});
