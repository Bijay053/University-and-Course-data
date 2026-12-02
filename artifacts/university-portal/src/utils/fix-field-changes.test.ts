import { describe, expect, it } from "vitest";
import { fixFieldChanges, unchangedFixResults } from "./fix-field-changes";

describe("legacy issue counters and saved field corrections", () => {
  it("partitions the completed 337-course run into 34 corrections and 303 unchanged", () => {
    const rows = Array.from({ length: 337 }, (_, id) => ({
      id, ok: true, attempted: true, outcome: "no_progress",
      target_fields: ["pte_overall", "toefl_overall"],
      updated_fields: id < 34 ? ["pte_overall", "toefl_overall"] : [],
    }));
    expect(fixFieldChanges(rows, ["pte_overall", "toefl_overall"]).valueUpdated).toBe(34);
    expect(unchangedFixResults(rows, ["pte_overall", "toefl_overall"])).toHaveLength(303);
    expect(rows.every((row) => row.outcome === "no_progress")).toBe(true);
  });

  it("does not mistake unrelated metadata, failed or unattempted results for corrections", () => {
    const rows = [
      { id: 1, outcome: "no_progress", updated_fields: ["requirement_status", "international_fee"] },
      { id: 2, outcome: "no_progress", ok: false, updated_fields: ["pte_overall"] },
      { id: 3, outcome: "no_progress", attempted: false, updated_fields: ["pte_overall"] },
      { id: 4, outcome: "no_progress", refreshed_evidence_fields: ["pte_overall"] },
    ];
    expect(fixFieldChanges(rows, ["pte_overall"]).valueUpdated).toBe(0);
    expect(unchangedFixResults(rows, ["pte_overall"]).map((row) => row.id)).toEqual([1, 4]);
  });

  it("uses the retained persisted field list before legacy aliases, matching the server", () => {
    const row = { id: 1, outcome: "no_progress", updated_fields: [],
      all_updated_fields: ["pte_writing", "requirement_status"] };
    expect(fixFieldChanges([row], ["pte_overall"]).valueUpdated).toBe(1);
    expect(unchangedFixResults([row], ["pte_overall"])).toHaveLength(0);
    expect(fixFieldChanges([{ ...row, all_updated_fields: [] }], ["pte_overall"]).valueUpdated).toBe(0);
    expect(fixFieldChanges([{ ...row, all_updated_fields: null }], ["pte_overall"]).valueUpdated).toBe(0);
  });
});
