// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("@/context/auth", () => ({ useAuth: () => ({ can: () => true, canAny: () => true }) }));
import { ApplicationConfirmation, readableReason } from "./application-confirmation";

afterEach(() => { cleanup(); vi.restoreAllMocks(); });
const json = (b: unknown, status = 200) => new Response(JSON.stringify(b), { status, headers: { "content-type": "application/json" } });
const review = {
  rows: [
    { id: 7, name: "BSc Nursing", url: "javascript:alert(1)", status: "held", reasonCodes: ["missing_fee"], evidence: { snippet: "<b>x</b>" }, candidateEvidence: [], sourceFailure: null },
    { id: null, name: "Ledger course", url: null, status: "held", reasonCodes: ["catalogue_unmatched"], evidence: {}, candidateEvidence: [], sourceFailure: null },
  ],
  total: 2, held: 2, excluded: 0, reasonCounts: { missing_fee: 1 }, catalogueBuckets: null, catalogueUnaccounted: null, verificationComplete: false,
};

it("shows holds safely and explains ledger rows", async () => {
  vi.spyOn(globalThis, "fetch").mockImplementation(async (u) =>
    String(u).includes("universities") ? json({ data: [{ id: 3, name: "Uni" }] }) : json(review));
  render(<QueryClientProvider client={new QueryClient()}><ApplicationConfirmation selectedUni="3" /></QueryClientProvider>);
  await screen.findByText("BSc Nursing");
  expect(screen.getByTestId("text-catalogue-coverage").textContent).toContain("has not run");
  fireEvent.click(screen.getByTestId("button-expand-application-7"));
  expect(screen.getByText(/Unusable URL/)).toBeTruthy();
  expect(screen.getByText("<b>x</b>")).toBeTruthy();
  expect(screen.getByTestId("button-confirm-7").textContent).toContain("normal review");
  fireEvent.click(screen.getByTestId("button-expand-application-ledger-1"));
  expect(screen.getByTestId("text-ledger-note-ledger-1").textContent).toContain("assistant course-URL flow");
  expect(readableReason("weird_code")).toBe("Weird code");
});
