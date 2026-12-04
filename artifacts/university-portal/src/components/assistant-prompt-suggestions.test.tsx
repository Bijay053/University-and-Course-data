import { describe, expect, it } from "vitest";
import { BUILT_IN_PROMPTS, filterSuggestions, mentionAt } from "./assistant-prompt-suggestions";

describe("prompt suggestions", () => {
  it("opens only for an @ at the start or after a space", () => {
    expect(mentionAt("@", 1)).toEqual({ start: 0, query: "" });
    expect(mentionAt("please @rem", 11)).toEqual({ start: 7, query: "rem" });
    expect(mentionAt("staff@aru.ac.uk", 15)).toBeNull();
    expect(mentionAt("@remove\nnext", 12)).toBeNull();
  });
  it("lists saved prompts first, without duplicating built-in ones, and filters by text", () => {
    const saved = ["remove online only courses from pending courses list", "my custom prompt"];
    const all = filterSuggestions(saved, "");
    expect(all.slice(0, 2).map(i => i.saved)).toEqual([true, true]);
    expect(all.length).toBe(2 + BUILT_IN_PROMPTS.length - 1);
    expect(filterSuggestions(saved, "part time").map(i => i.text))
      .toEqual(["remove Part time only courses from pending courses list"]);
  });
});
