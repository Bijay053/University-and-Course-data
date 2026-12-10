// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AssistantCodeRepair, type CodeRepair } from "./assistant-code-repair";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

const passed: CodeRepair = {
  id: "rep", field: "study_mode", fieldLabel: "study mode", status: "passed",
  phase: "Fix passed sandbox validation; waiting for the owner to release it", error: null,
  diagnosis: { reproduced: 2, model: { diagnosis: "A label suffix is appended to the mode." } },
  patch: "--- a/x\n+++ b/x\n-bad\n", patchSha256: "a".repeat(64), files: ["app/services/scraper/extractors/study_mode.py"],
  validation: {
    passed: true, fixed: 2, controls: 12, reasons: [],
    rows: [{ rowId: 1, name: "Law LLB", url: "https://u/law", stored: "On Campus Apply now",
      currentExtractor: "On Campus Apply now", draftedExtractor: "On Campus", status: "fixed" }],
    tests: { suites: ["tests/test_study_mode.py"], total: 388, newFailures: [], preexistingFailures: [] },
  },
  releaseRevision: null, release: null, reextraction: null, canRelease: true,
};

it("shows the before/after diff and test results, and releases only after owner confirmation", async () => {
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(json(passed))
    .mockResolvedValueOnce(json({ ...passed, status: "release_approved", canRelease: false }));
  render(<AssistantCodeRepair jobId="job" repairRef={{ id: "rep", field: "study_mode" }} />);
  await screen.findByText("Law LLB");
  expect(screen.getByText("On Campus")).toBeTruthy();
  expect(screen.getByText(/388 tests in 1 files · 0 new failure/)).toBeTruthy();
  fireEvent.click(screen.getByTestId("button-release-code-repair-rep"));
  expect(fetcher).toHaveBeenCalledTimes(1);
  fireEvent.click(await screen.findByTestId("button-confirm-release-rep"));
  await waitFor(() => expect(screen.getByTestId("code-repair-status-rep").textContent).toBe("Release approved"));
  const [url, init] = fetcher.mock.calls[1];
  expect(String(url)).toContain("/assistant/code-repairs/rep/release");
  expect(JSON.parse(init?.body as string)).toEqual({ patchSha256: "a".repeat(64), confirm: true });
});

it("keeps following an approved release through re-extraction", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const fetcher = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(json(passed))
      .mockResolvedValueOnce(json({ ...passed, status: "release_approved", canRelease: false }))
      .mockResolvedValueOnce(json({ ...passed, status: "release_approved", canRelease: false }))
      .mockResolvedValueOnce(json({ ...passed, status: "release_failed", canRelease: false, error: "The guarded release stopped (exit 1)" }));
    render(<AssistantCodeRepair jobId="job" repairRef={{ id: "rep", field: "study_mode" }} />);
    fireEvent.click(await screen.findByTestId("button-release-code-repair-rep"));
    fireEvent.click(await screen.findByTestId("button-confirm-release-rep"));
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3));
    await vi.advanceTimersByTimeAsync(15000);
    await waitFor(() => expect(screen.getByTestId("code-repair-status-rep").textContent).toBe("Release failed"));
    expect(screen.getByText(/guarded release stopped/)).toBeTruthy();
    expect(fetcher).toHaveBeenCalledTimes(4);
  } finally { vi.useRealTimers(); }
});

it("never offers release to staff or for a failed draft", async () => {
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(json({ ...passed, canRelease: false }));
  render(<AssistantCodeRepair jobId="job" repairRef={{ id: "rep", field: "study_mode" }} />);
  await screen.findByText(/portal owner must release/);
  expect(screen.queryByTestId("button-release-code-repair-rep")).toBeNull();
  cleanup();
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(json({
    ...passed, status: "failed", canRelease: false, error: "No fix passed validation",
    validation: { ...passed.validation, passed: false, reasons: ["Art BA (unaffected control course): study mode would change"] },
  }));
  render(<AssistantCodeRepair jobId="job" repairRef={{ id: "rep", field: "study_mode" }} />);
  expect((await screen.findAllByText(/unaffected control course/)).length).toBeGreaterThan(0);
  expect(screen.queryByTestId("button-release-code-repair-rep")).toBeNull();
});

it("shows rung badge, cross-university replay summary, and one-click rollback for auto-applied config", async () => {
  const configApplied: CodeRepair = {
    ...passed,
    id: "cfg1",
    status: "config_applied",
    rung: "config_repair",
    rungLabel: "Rung 2 · Config repair (university YAML recipe)",
    canRelease: false,
    canRollback: true,
    release: { versionId: "cfg-123456" },
    summary: {
      rung: "config_repair",
      risk: "low",
      riskReason: "University-only YAML seed change",
      crossUniversity: { universitiesChecked: 4, pagesReplayed: 12, droppedEligible: 0, newWrongValues: 0, passed: true },
      cost: { tokens: 1500, usd: 0.012, elapsedSeconds: 42 },
    },
  };
  const fetcher = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(json(configApplied))
    .mockResolvedValueOnce(json({ ...configApplied, status: "rolled_back", canRollback: false }));
  render(<AssistantCodeRepair jobId="job" repairRef={{ id: "cfg1", field: "config_yaml" }} />);
  await screen.findByTestId("code-repair-rung-cfg1");
  expect(screen.getByTestId("code-repair-cross-cfg1").textContent).toContain("4 universities");
  fireEvent.click(screen.getByTestId("button-rollback-code-repair-cfg1"));
  await waitFor(() => expect(screen.getByTestId("code-repair-status-cfg1").textContent).toBe("Rolled back"));
  expect(String(fetcher.mock.calls[1][0])).toContain("/assistant/code-repairs/cfg1/rollback");
});

it("renders structured developer brief for escalated out-of-scope reports", async () => {
  const escalated: CodeRepair = {
    ...passed,
    id: "esc1",
    status: "escalated",
    rung: "escalate",
    rungLabel: "Rung 4 · Escalate to developer",
    canRelease: false,
    developerBrief: {
      blockedBy: "Outside scraper/assistant scope (frontend ui)",
      details: "Staff reported a button overflow on the history card.",
      acceptanceCriteria: ["Hash badge wraps cleanly inside card"],
      category: "frontend_ui",
      markdown: "",
    },
  };
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(json(escalated));
  render(<AssistantCodeRepair jobId="job" repairRef={{ id: "esc1", field: "frontend_ui" }} />);
  const brief = await screen.findByTestId("code-repair-brief-esc1");
  expect(brief.textContent).toContain("Blocked By:");
  expect(brief.textContent).toContain("Acceptance Criteria:");
  expect(screen.queryByTestId("button-release-code-repair-esc1")).toBeNull();
});

it("shows cost, shared-gate scope, and Continue repair action when a repair stops on token cap", async () => {
  const capped: CodeRepair = {
    ...passed,
    id: "cov1",
    status: "failed",
    phase: "No fix passed validation; nothing was changed",
    error: "Repair stopped: per-repair LLM token cap reached (174,231 / 600,000 tokens; hard ceiling 1,500,000).",
    canRelease: false,
    canContinue: true,
    cost: { tokens: 174231, usd: 1.1234, tokenCap: 600000, hardTokenCeiling: 1500000, elapsedSeconds: 42 },
    checkpoint: { attempt: 2, tokensUsed: 174231, tokenCap: 600000, hardTokenCeiling: 1500000, stopReason: "token_cap" },
    sharedGateScope: {
      sharedFiles: ["app/services/scraper/application_policy.py"],
      primaryUniversity: "Coventry University",
      coAffectedUniversities: [
        { universityId: 2, universityName: "University of Worcester", heldCount: 88 },
        { universityId: 3, universityName: "University of West London", heldCount: 64 },
      ],
    },
  };
  const fetcher = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(json(capped))
    .mockResolvedValueOnce(json({ ...capped, status: "queued", canContinue: false, error: null, phase: "Resuming repair from attempt 2" }))
    .mockResolvedValue(json({ ...capped, status: "queued", canContinue: false, error: null }));

  render(<AssistantCodeRepair jobId="job_cov" repairRef={{ id: "cov1", field: "eligibility" }} />);
  expect((await screen.findByTestId("code-repair-cost-cov1")).textContent).toContain("$1.1234");
  expect(screen.getByTestId("code-repair-cost-cov1").textContent).toContain("174,231");
  expect(screen.getByTestId("code-repair-shared-gate-cov1").textContent).toContain("University of Worcester (88 held)");
  fireEvent.click(screen.getByTestId("button-continue-code-repair-cov1"));
  await waitFor(() => expect(screen.getByTestId("code-repair-status-cov1").textContent).toBe("Queued"));
  expect(String(fetcher.mock.calls[1][0])).toContain("/assistant/code-repairs/cov1/continue");
});
