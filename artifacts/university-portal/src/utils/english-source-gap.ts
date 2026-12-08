/**
 * Reviewer-facing diagnosis for courses whose official English requirements
 * could not be verified by repair. The server stores it as a scrape warning:
 * `english_source_gap:<category>|<checked official URL>`.
 */
export type EnglishSourceGapCategory =
  | "alternatives_not_published"
  | "no_published_profile"
  | "non_course_page"
  | "page_unavailable"
  | "statement_not_confirmed";

export interface EnglishSourceGap {
  category: EnglishSourceGapCategory;
  checkedUrl: string | null;
  label: string;
  message: string;
}

const PREFIX = "english_source_gap:";

export const ENGLISH_SOURCE_GAP_LABELS: Record<EnglishSourceGapCategory, { label: string; message: string }> = {
  alternatives_not_published: {
    label: "PTE/TOEFL not published for this requirement",
    message: "The checked course page and admissions widgets publish a higher course-specific IELTS requirement but no PTE/TOEFL scores. Any stored alternative values need staff review; they must not be inferred from IELTS. In the Scrape Assistant, use “Clear PTE and TOEFL scores for row <number>”, or explicitly set each confirmed score. Staff-provided scores are not independently verified.",
  },
  no_published_profile: {
    label: "No published English profile",
    message: "The official course page and its admissions widgets publish no complete IELTS profile for this course.",
  },
  non_course_page: {
    label: "Not a course page",
    message: "The saved official page is not an individual course page (for example a subject hub), so it cannot establish this course's English requirements.",
  },
  page_unavailable: {
    label: "Official page unavailable",
    message: "The official page could not be read; stored English values were left unchanged.",
  },
  statement_not_confirmed: {
    label: "English statement needs checking",
    message: "The official page publishes an English statement that could not be confirmed automatically.",
  },
};

export function isEnglishSourceGapWarning(warning: string): boolean {
  return warning.startsWith(PREFIX);
}

export function parseEnglishSourceGap(warnings: readonly string[] | null | undefined): EnglishSourceGap | null {
  for (const warning of warnings ?? []) {
    if (!isEnglishSourceGapWarning(warning)) continue;
    const body = warning.slice(PREFIX.length);
    const separator = body.indexOf("|");
    const category = (separator < 0 ? body : body.slice(0, separator)) as EnglishSourceGapCategory;
    const info = ENGLISH_SOURCE_GAP_LABELS[category];
    if (!info) continue;
    const url = separator < 0 ? "" : body.slice(separator + 1);
    return { category, checkedUrl: /^https:\/\//.test(url) ? url : null, ...info };
  }
  return null;
}

/** Scrape warnings other than the English-source diagnosis (shown separately). */
export function otherScrapeWarnings(warnings: readonly string[] | null | undefined): string[] {
  return (warnings ?? []).filter((warning) => !isEnglishSourceGapWarning(warning));
}
