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
