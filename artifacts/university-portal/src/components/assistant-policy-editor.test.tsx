// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AssistantPolicyControls, AssistantPolicyEditor, type PolicyRule, type PolicyState } from "./assistant-policy-editor";

const json = (data: unknown, status = 200) =>
  Promise.resolve(new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } }));

const rule: PolicyRule = {
  id: "r1", kind: "exclude", title: "No online", plainEnglish: "Exclude online-only courses", enabled: true, reasonCode: "online",
  match: { target: "title_and_url", anyPatterns: ["online"], excludePatterns: [], requireFullTime: false, requireOnCampus: false, requireInternationalFee: false, tbcField: null },
};
const state: PolicyState = {
  version: 2, rules: [rule], summary: "2 rules active",
  history: [{ version: 2, summary: "Current", createdAt: null, rules: [rule] }, { version: 1, summary: "Old", createdAt: null, rules: [] }],
};
const preview = { baseVersion: 2, digest: "dg1", total: 120, changed: 7, transitions: [{ from: "eligible", to: "excluded", count: 7 }], protectedCount: 33 };

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe("AssistantPolicyEditor", () => {
  it("editing invalidates preview; apply sends digest", async () => {
    const f = vi.spyOn(globalThis, "fetch").mockImplementation((url, init) => {
      const u = String(url);
      if (u.endsWith("/preview")) return json(preview);
      if (u.endsWith("/apply")) return json({ ...state, version: 3, impact: preview });
      void init;
      return json(state);
    });
    render(<AssistantPolicyEditor />);
    await screen.findByTestId("policy-rule-r1");
    expect((screen.getByTestId("button-policy-preview") as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(screen.getByTestId("input-policy-title-r1"), { target: { value: "No online study" } });
    expect(screen.getByTestId("policy-preview-required")).toBeTruthy();
    fireEvent.click(screen.getByTestId("button-policy-preview"));
    await screen.findByTestId("policy-preview-result");
    expect(screen.getByTestId("text-policy-protected").textContent).toBe("33");
    fireEvent.click(screen.getByTestId("toggle-policy-requireOnCampus-r1"));
    expect(screen.queryByTestId("policy-preview-result")).toBeNull();
    fireEvent.click(screen.getByTestId("button-policy-preview"));
    await screen.findByTestId("policy-preview-result");
    fireEvent.click(screen.getByTestId("button-policy-apply"));
    await screen.findByTestId("policy-editor-notice");
    const call = f.mock.calls.find(c => String(c[0]).endsWith("/apply"))!;
    const body = JSON.parse(String(call[1]!.body));
    expect(body.previewDigest).toBe("dg1");
    expect(body.rules[0].match.requireOnCampus).toBe(true);
    expect(screen.getByTestId("policy-editor-notice").textContent).toContain("33 published");
  });

  it("rollback previews history rules then posts digest", async () => {
    const f = vi.spyOn(globalThis, "fetch").mockImplementation(url => {
      const u = String(url);
      if (u.endsWith("/preview")) return json(preview);
      if (u.endsWith("/rollback")) return json({ ...state, version: 3 });
      return json(state);
    });
    render(<AssistantPolicyEditor />);
    fireEvent.click(await screen.findByTestId("button-policy-rollback-1"));
    await screen.findByTestId("policy-preview-result");
    const pv = JSON.parse(String(f.mock.calls.find(c => String(c[0]).endsWith("/preview"))![1]!.body));
    expect(pv.rules).toEqual([]);
    fireEvent.click(screen.getByTestId("button-policy-apply"));
    await waitFor(() => expect(f.mock.calls.some(c => String(c[0]).endsWith("/rollback"))).toBe(true));
    const rb = JSON.parse(String(f.mock.calls.find(c => String(c[0]).endsWith("/rollback"))![1]!.body));
    expect(rb).toMatchObject({ baseVersion: 2, targetVersion: 1, previewDigest: "dg1" });
  });

  it("shows load errors", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(() => json({ error: "nope" }, 500));
    render(<AssistantPolicyEditor />);
    expect((await screen.findByTestId("policy-editor-error")).textContent).toBeTruthy();
  });

  it("mounts lazily only when opened", async () => {
    const f = vi.spyOn(globalThis, "fetch").mockImplementation(() => json(state));
    render(<AssistantPolicyControls />);
    expect(screen.queryByTestId("assistant-policy-editor")).toBeNull();
    expect(f).not.toHaveBeenCalled();
    const d = screen.getByTestId("assistant-policy-controls") as HTMLDetailsElement;
    d.open = true;
    fireEvent(d, new Event("toggle"));
    await screen.findByTestId("assistant-policy-editor");
    expect(f).toHaveBeenCalled();
  });
});
