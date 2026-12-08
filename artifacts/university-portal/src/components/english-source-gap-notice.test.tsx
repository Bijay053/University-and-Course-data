// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { EnglishSourceGapNotice } from "./english-source-gap-notice";
import { otherScrapeWarnings, parseEnglishSourceGap } from "@/utils/english-source-gap";
import { englishSourceGapReportPrefill } from "@/pages/scraping";

const URL = "https://www.aru.ac.uk/study/undergraduate/example";

describe("English source gap diagnosis", () => {
  it("flags unpublished alternatives without claiming verified IELTS is unverified", () => {
    const gap = parseEnglishSourceGap([`english_source_gap:alternatives_not_published|${URL}`])!;
    render(<EnglishSourceGapNotice gap={gap} courseId={58} />);
    expect(screen.getByTestId("english-source-gap-label-58").textContent)
      .toContain("PTE/TOEFL not published for this requirement");
    expect(screen.getByTestId("english-source-gap-label-58").textContent)
      .not.toContain("English not verified");
    expect(screen.getByTestId("english-source-gap-58").textContent).toContain("Clear PTE and TOEFL");
    expect(screen.getByTestId("english-source-gap-58").textContent).toContain("not independently verified");
  });
  it("parses each stored reason and keeps other warnings separate", () => {
    const warnings = ["confidence_low", `english_source_gap:non_course_page|${URL}`];
    expect(parseEnglishSourceGap(warnings)).toMatchObject({
      category: "non_course_page", checkedUrl: URL, label: "Not a course page",
    });
    expect(otherScrapeWarnings(warnings)).toEqual(["confidence_low"]);
    expect(parseEnglishSourceGap([`english_source_gap:no_published_profile|${URL}`])?.label)
      .toBe("No published English profile");
    expect(parseEnglishSourceGap([`english_source_gap:page_unavailable|${URL}`])?.label)
      .toBe("Official page unavailable");
    expect(parseEnglishSourceGap(["english_source_gap:unknown|x"])).toBeNull();
    expect(parseEnglishSourceGap(["english_source_gap:page_unavailable|javascript:alert(1)"])?.checkedUrl).toBeNull();
  });

  it("shows the reason, the official page checked and both reviewer actions", () => {
    const gap = parseEnglishSourceGap([`english_source_gap:no_published_profile|${URL}`])!;
    const onEdit = vi.fn();
    const onReport = vi.fn();
    render(<EnglishSourceGapNotice gap={gap} courseId={7} onEdit={onEdit} onReport={onReport} />);
    expect(screen.getByTestId("english-source-gap-label-7").textContent).toContain("No published English profile");
    expect(screen.getByTestId("english-source-gap-url-7").getAttribute("href")).toBe(URL);
    fireEvent.click(screen.getByTestId("english-source-gap-edit-7"));
    fireEvent.click(screen.getByTestId("english-source-gap-report-7"));
    expect(onEdit).toHaveBeenCalledOnce();
    expect(onReport).toHaveBeenCalledOnce();
  });

  it("prefills an English official-URL request naming the checked page", () => {
    const gap = parseEnglishSourceGap([`english_source_gap:non_course_page|${URL}`])!;
    const prefill = englishSourceGapReportPrefill({ courseName: "Nursing", courseWebsite: URL }, gap);
    expect(prefill.fields).toEqual(["english"]);
    expect(prefill.description).toContain(URL);
    expect(prefill.description).toContain("not a course page");
  });
});
