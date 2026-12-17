import { Fragment, useEffect, useState, useRef, useCallback, useMemo } from "react";
import type { UniversityCourseCounts } from "@workspace/api-client-react";
import { PublishedFeeVariants, feeVariantAuthority, type FeeVariantCarrier } from "@/components/published-fee-variants";
import { shouldLoadForBackgroundJob } from "@/utils/scraping-poll-guard";
import { mergeReextractFieldResults } from "@/utils/reextract-field-aggregation";
import { fixFieldChanges, unchangedFixResults } from "@/utils/fix-field-changes";
import { FixFieldCounts } from "@/components/fix-field-counts";
import { IntakeFeeSchedules, type IntakeFeeScheduleSnapshot } from "@/components/intake-fee-schedules";
import { groupLegacyCampusRows, legacyCampusGroupName, legacyCampusReviewFees } from "@/utils/legacy-campus-groups";
import { useListUniversities } from "@workspace/api-client-react";
import { useToast } from "@/hooks/use-toast";
import { useAuth } from "@/context/auth";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { ChevronsUpDown, Search } from "lucide-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogFooter } from "@/components/ui/dialog";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Textarea } from "@/components/ui/textarea";
import {
  FileSpreadsheet, CheckCircle2, Clock, AlertCircle, RefreshCw,
  Globe, Zap, Loader2, X, ExternalLink, Bot, ArrowRight,
  Eye, Pencil, Trash2, Check, XCircle, CheckCheck, Save,
  Square, StopCircle, Play, ShieldCheck, Info, PlusCircle, ChevronDown, AlertTriangle, Sparkles,
  Database, Download, RotateCcw, Activity,
} from "lucide-react";
import { Link } from "wouter";
import { confirmCourseEditNavigation, confirmHistoryReportDiscard, hasUnsavedCourseReports, registerCourseEditNavigationGuard, subscribeCourseReportGuardChanges } from "@/lib/course-edit-navigation-guard";
import { getFetchErrorMessage, readResponseJson } from "@/lib/readResponseJson";
import { Can, useCan } from "@/components/can";
import {
  ReviewScrapedCoursesTable,
  type ReviewStagedCourse,
  type ReviewEvidenceItem,
} from "@/components/review-scraped-courses-table";
import { AccuracyGatePanel, type AccuracyGateReport } from "@/components/accuracy-gate-panel";
import { ScrapeJobCard } from "@/components/scrape-job-card";
import { ScrapePromptAssistant } from "@/components/scrape-prompt-assistant";
import { CurrentReviewSummary } from "@/components/current-review-summary";
import {
  ReviewRunBreakdown,
  RunCoverageSummary,
  type ReviewRunBreakdownItem,
  type RunCoverageReport,
} from "@/components/run-coverage-summary";
import { isPendingReviewStatus } from "@/utils/pending-review-count";
import { preferFreshRepair, startVisiblePolling } from "@/lib/visible-polling";
import { CourseReport, type CourseReportPrefillCourse } from "@/components/course-report";
import { EnglishSourceGapNotice } from "@/components/english-source-gap-notice";
import {
  ENGLISH_SOURCE_GAP_LABELS, otherScrapeWarnings, parseEnglishSourceGap,
  type EnglishSourceGap, type EnglishSourceGapCategory,
} from "@/utils/english-source-gap";
import { DurationReviewNotice, type DurationReviewStatus } from "@/components/duration-review-status";
import { TargetedRetryAllFilteredNotice, type TargetedRetryDiagnostic } from "@/components/targeted-retry-diagnostic";
import { DatedCatalogueReview } from "@/components/dated-catalogue-review";
import { ApplicationConfirmation } from "@/components/application-confirmation";
import { QualificationRefresh } from "@/components/qualification-refresh";
import { ApprovedQualificationCohorts } from "@/components/approved-qualification-cohorts";
import { DEGREE_LEVELS, FEE_TERM_OPTIONS, STUDY_LOADS, STUDY_MODES } from "@/lib/course-constants";
import { blockedApprovalIds, isPartTimeOnlyCourse, PART_TIME_APPROVAL_REASON } from "@/utils/part-time-approval";

function optionsIncludingCurrent(options: string[], current: string | null): string[] {
  return current && !options.includes(current) ? [current, ...options] : options;
}

type ImportJob = {
  id: number;
  universityName: string;
  fileName: string;
  status: string;
  totalRows: number | null;
  importedRows: number | null;
  skippedRows: number | null;
  errorMessage: string | null;
  createdAt: string;
  completedAt: string | null;
};

type UniStat = {
  id: number;
  name: string;
  country: string;
  city: string;
  courseCount: number;
};

type ApprovalSummary = {
  totalCourses: number;
  validSamples: number;
  rejectedSamples: number;
  sampleTotal: number;
  validExamples: string[];
  rejectedExamples: string[];
  estimatedMinutes: number;
};

type ScrapeStatusResponse = {
  universityName?: string;
  url?: string;
  logs?: ScrapeLog[];
  logIndex?: number;
  status?: string;
  imported?: number;
  skipped?: number;
  errors?: number;
  totalFound?: number;
  awaitingApproval?: ApprovalSummary;
};

type RemovalCandidate = {
  courseId: number;
  courseName: string;
  courseWebsite: string | null;
  status: string;
  decision: "remove" | "keep" | null;
  decidedBy: string | null;
  decidedAt: string | null;
};

type RemovalReconciliation = {
  jobId: string;
  ready: boolean;
  fullCatalogueScope: boolean;
  blockedReason: string | null;
  warning: string | null;
  stagedCount: number;
  approvedLinkedCount: number;
  rejectedOrUnlinkedCount: number;
  duplicateLinkedCourseIds: number[];
  courses: RemovalCandidate[];
};

type ScrapeLog = {
  event: string;
  message?: string;
  name?: string;
  status?: string;
  current?: number;
  total?: number;
  totalFound?: number;
  imported?: number;
  skipped?: number;
  errors?: number;
  phase?: string;
  sampleResult?: "valid" | "rejected";
  // approval_required fields
  totalCourses?: number;
  validSamples?: number;
  rejectedSamples?: number;
  sampleTotal?: number;
  validExamples?: string[];
  rejectedExamples?: string[];
  estimatedMinutes?: number;
};

const REVIEWABLE_TERMINAL_STATUSES = new Set([
  "completed",
  "completed_with_errors",
  "completed_with_warnings",
  "stopped",
]);

function resultFromCompletedStatus(data: ScrapeStatusResponse): ScrapeLog {
  const imported = data.imported ?? 0;
  const skipped = data.skipped ?? 0;
  const errors = data.errors ?? 0;
  const totalFound = data.totalFound ?? imported + skipped + errors;

  return {
    event: "done",
    message: `══ DONE ══ Found:${totalFound} | Staged:${imported} | Skipped:${skipped} | Errors:${errors}`,
    totalFound,
    imported,
    skipped,
    errors,
    phase: "complete",
  };
}

type StagedCourse = FeeVariantCarrier & {
  intakeFeeSchedules?: IntakeFeeScheduleSnapshot;
  lastQualificationApproval?: {
    rowId: number; jobId: string; universityId: number; reasonCode: string; attemptedAt: string;
  } | null;
  id: number;
  courseQuality?: CourseQualityData;
  scrapeJobId: string;
  universityId: number;
  courseName: string;
  category: string | null;
  subCategory: string | null;
  courseWebsite: string | null;
  courseLocation: string | null;
  duration: number | null;
  durationTerm: string | null;
  durationReviewStatus?: DurationReviewStatus | null;
  studyMode: string | null;
  degreeLevel: string | null;
  studyLoad: string | null;
  language: string | null;
  description: string | null;
  otherRequirement: string | null;
  internationalFee: number | null;
  feeTerm: string | null;
  feeYear: number | null;
  tbcFields?: string[] | null;
  currency: string | null;
  ieltsOverall: number | null;
  ieltsListening: number | null;
  ieltsSpeaking: number | null;
  ieltsWriting: number | null;
  ieltsReading: number | null;
  pteOverall: number | null;
  pteListening: number | null;
  pteSpeaking: number | null;
  pteWriting: number | null;
  pteReading: number | null;
  toeflOverall: number | null;
  toeflListening: number | null;
  toeflSpeaking: number | null;
  toeflWriting: number | null;
  toeflReading: number | null;
  cambridgeOverall: number | null;
  duolingoOverall: number | null;
  intakeMonths: string[] | null;
  academicLevel: string | null;
  academicScore: number | null;
  scoreType: string | null;
  academicCountry: string | null;
  requirementStatus?: CourseRequirementStatus | null;
  scholarship: string | null;
  studentMarket: string | null;
  deliveryMode: string | null;
  internationalEligible: boolean | null;
  onCampusAvailable: boolean | null;
  eligibilityStatus: string | null;
  eligibilityReason: string | null;
  eligibilityConfidence: number | null;
  autoPublishStatus: string | null;
  decisionScore: number | null;
  status: string;
  completeness: number | null;
  notes: string | null;
  scrapeWarnings: string[] | null;
  extractionMethod?: unknown;
  extraction_method?: unknown;
  createdAt: string;
};

const EDITABLE_COURSE_FIELDS = [
  "courseName", "category", "subCategory", "degreeLevel", "studyMode", "duration",
  "durationTerm", "studyLoad", "internationalFee", "currency", "feeTerm",
  "ieltsOverall", "ieltsListening", "ieltsReading", "ieltsWriting", "ieltsSpeaking",
  "pteOverall", "pteListening", "pteReading", "pteWriting", "pteSpeaking",
  "toeflOverall", "toeflListening", "toeflReading", "toeflWriting", "toeflSpeaking",
  "cambridgeOverall", "duolingoOverall", "intakeMonths", "courseWebsite",
  "courseLocation", "description", "otherRequirement",
] as const satisfies readonly (keyof StagedCourse)[];

function hasUnsavedCourseEdits(current: StagedCourse, loaded: StagedCourse): boolean {
  return EDITABLE_COURSE_FIELDS.some(field => {
    if (field === "intakeMonths") {
      return (current.intakeMonths ?? []).join(", ") !== (loaded.intakeMonths ?? []).join(", ");
    }
    return (current[field] ?? "") !== (loaded[field] ?? "");
  });
}

const COURSE_DRAFT_PREFIX = "staged-course-draft:v1:";
const COURSE_DRAFT_MAX_AGE_MS = 24 * 60 * 60 * 1000;
type CourseDraft = {
  savedAt: number;
  baseline: Partial<StagedCourse>;
  changes: Partial<StagedCourse>;
};

function editableSnapshot(course: StagedCourse): Partial<StagedCourse> {
  return Object.fromEntries(EDITABLE_COURSE_FIELDS.map(field => [field, course[field]])) as Partial<StagedCourse>;
}

function courseDraftKey(userId: number, reviewJobId: string, course: StagedCourse): string {
  return `${COURSE_DRAFT_PREFIX}${userId}:${encodeURIComponent(reviewJobId)}:${encodeURIComponent(course.scrapeJobId)}:${course.universityId}:${course.id}`;
}

function readCourseDraft(key: string, loaded: StagedCourse): CourseDraft | null {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return null;
    const draft: CourseDraft = JSON.parse(raw);
    const baseline = editableSnapshot(loaded);
    if (!draft || !Number.isFinite(draft.savedAt) || draft.savedAt > Date.now()
      || Date.now() - draft.savedAt > COURSE_DRAFT_MAX_AGE_MS
      || JSON.stringify(draft.baseline) !== JSON.stringify(baseline)
      || !draft.changes || typeof draft.changes !== "object" || Array.isArray(draft.changes)
      || !Object.keys(draft.changes).length
      || Object.keys(draft.changes).some(field => !EDITABLE_COURSE_FIELDS.includes(field as typeof EDITABLE_COURSE_FIELDS[number]))) {
      localStorage.removeItem(key);
      return null;
    }
    return draft;
  } catch {
    // Corrupt or inaccessible browser storage cannot be used for recovery.
    try { localStorage.removeItem(key); } catch { /* storage unavailable */ }
    return null;
  }
}

function pruneExpiredCourseDrafts(): void {
  try {
    for (let index = localStorage.length - 1; index >= 0; index--) {
      const key = localStorage.key(index);
      if (!key?.startsWith(COURSE_DRAFT_PREFIX)) continue;
      let savedAt: unknown;
      try { savedAt = JSON.parse(localStorage.getItem(key) ?? "").savedAt; } catch { /* invalid draft */ }
      if (typeof savedAt !== "number" || !Number.isFinite(savedAt)
        || savedAt > Date.now() || Date.now() - savedAt > COURSE_DRAFT_MAX_AGE_MS) {
        localStorage.removeItem(key);
      }
    }
  } catch { /* Browser storage may be disabled. */ }
}

const SAVED_FEE_FIELDS = [
  "internationalFee", "currency", "feeTerm", "feeYear", "feeSelection",
  "feeVariants", "fee_variants", "intakeFeeSchedules", "extractionMethod", "extraction_method",
] as const satisfies readonly (keyof StagedCourse)[];
type RequirementState = "numeric" | "qualification_based" | "missing" | "unverified";
type EnglishRequirementState = "verified" | "overall_only" | "missing" | "not_required" | "tbc" | "unknown";
type CourseRequirementStatus = {
  academic: {
    state: RequirementState;
    sourceUrl?: string;
    requirementText?: string;
  };
  englishComponents: {
    state: EnglishRequirementState;
    missingFields?: string[];
    sourceUrl?: string;
    source?: "course" | "central";
  };
};

function stringOrUndefined(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value.trim() : undefined;
}

export function normalizeRequirementStatus(value: unknown): CourseRequirementStatus | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  const academicRaw = raw.academic && typeof raw.academic === "object"
    ? raw.academic as Record<string, unknown>
    : {};
  const englishValue = raw.englishComponents ?? raw.english_components;
  const englishRaw = englishValue && typeof englishValue === "object"
    ? englishValue as Record<string, unknown>
    : {};
  const missingFieldsValue = englishRaw.missingFields ?? englishRaw.missing_fields;
  const academicStates = new Set<RequirementState>(["numeric", "qualification_based", "missing", "unverified"]);
  const englishStates = new Set<EnglishRequirementState>(["verified", "overall_only", "missing", "not_required", "tbc", "unknown"]);
  const academicState = academicRaw.state;
  const englishState = englishRaw.state;
  if (!academicStates.has(academicState as RequirementState)
    || !englishStates.has(englishState as EnglishRequirementState)) return null;
  const rawSource = stringOrUndefined(englishRaw.source);
  return {
    academic: {
      state: academicState as RequirementState,
      sourceUrl: stringOrUndefined(academicRaw.sourceUrl ?? academicRaw.source_url),
      requirementText: stringOrUndefined(academicRaw.requirementText ?? academicRaw.requirement_text),
    },
    englishComponents: {
      state: englishState as EnglishRequirementState,
      sourceUrl: stringOrUndefined(englishRaw.sourceUrl ?? englishRaw.source_url),
      source: rawSource === "course" || rawSource === "central" ? rawSource : undefined,
      missingFields: Array.isArray(missingFieldsValue)
        ? missingFieldsValue
            .filter((field): field is string => typeof field === "string" && Boolean(field.trim()))
            .map((field) => field.trim())
        : undefined,
    },
  };
}

function normalizeStagedCourse(course: StagedCourse & {
  requirement_status?: unknown;
  requirementStatus?: unknown;
  duration_review_status?: DurationReviewStatus | null;
}): StagedCourse {
  return {
    ...course,
    requirementStatus: normalizeRequirementStatus(
      course.requirementStatus ?? course.requirement_status,
    ),
    durationReviewStatus: course.durationReviewStatus ?? course.duration_review_status ?? null,
  };
}

export function requirementRepairFields(course: Pick<StagedCourse, "requirementStatus">): string[] {
  const status = course.requirementStatus;
  if (!status) return [];
  const fields: string[] = [];
  if (status.academic.state === "missing" || status.academic.state === "unverified") {
    fields.push("academic_level", "academic_score", "score_type", "other_requirement");
  }
  if (status.englishComponents.state === "missing" || status.englishComponents.state === "unknown") {
    fields.push("english_requirements");
  }
  return fields;
}

function readableRequirementField(field: string): string {
  return field.replace(/^ielts[_ ]?/i, "").replace(/_/g, " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function unresolvedRequirementLabel(status: CourseRequirementStatus): string {
  const academic = ["missing", "unverified"].includes(status.academic.state);
  const english = ["missing", "unknown"].includes(status.englishComponents.state);
  if (academic && english) return "Academic + English";
  if (academic) return status.academic.state === "missing" ? "Academic missing" : "Academic unverified";
  return status.englishComponents.state === "missing" ? "English missing" : "English unverified";
}

function requirementStatusNeedsSource(status: CourseRequirementStatus | null | undefined): boolean {
  if (!status) return false;
  return (
    (["missing", "unverified"] as RequirementState[]).includes(status.academic.state)
    && !status.academic.sourceUrl
  ) || (
    (["missing", "unknown"] as EnglishRequirementState[]).includes(status.englishComponents.state)
    && !status.englishComponents.sourceUrl
  );
}

export type ScrapingInitialReviewState = {
  courses: StagedCourse[];
  universityId: number;
  jobId: string;
  coverageReport?: RunCoverageReport | null;
  runBreakdown?: ReviewRunBreakdownItem[];
};

type ReviewEvidence = {
  id: number;
  fieldKey: string;
  candidateValue: string | null;
  sourceUrl: string | null;
  pageType: string | null;
  extractionMethod: string | null;
  snippet: string | null;
  confidence: number | null;
  decisionStatus: string;
  selected: boolean;
};

type ReviewConflict = {
  id: number;
  fieldKey: string;
  valueA: string | null;
  valueB: string | null;
  reason: string | null;
  status: string;
};

type CourseQualityIssue = {
  code: string;
  label: string;
  severity: "critical" | "warning" | "info";
  field: string;
  detail: string;
};

type CourseQualityBreakdown = {
  fill: boolean;
  quality: "good" | "medium" | "low" | null;
  issues: string[];
};

type CourseQualityData = {
  id: number;
  course_name: string;
  score: number;
  tier: "good" | "review" | "risky";
  label: string;
  issues: CourseQualityIssue[];
  breakdown: Record<string, CourseQualityBreakdown>;
};

type CourseReviewPayload = {
  course: StagedCourse;
  evidence: ReviewEvidence[];
  conflicts: ReviewConflict[];
};

export function formatRecoveryDiagnosticMessage(log: {
  message?: string;
  missing_required_fields?: unknown;
  missing_required_field_labels?: unknown;
}): string {
  const message = log.message ?? "";
  if (/missing required facts:/i.test(message)) return message;
  const labels = Array.isArray(log.missing_required_field_labels)
    ? log.missing_required_field_labels.filter(
        (label): label is string => typeof label === "string" && label.trim().length > 0,
      )
    : [];
  const fields = Array.isArray(log.missing_required_fields)
    ? log.missing_required_fields.filter(
        (field): field is string => typeof field === "string" && field.trim().length > 0,
      )
    : [];
  const readable = labels.length === fields.length
    ? labels
    : fields.map((field) =>
        field
          .replace(/_/g, " ")
          .replace(/\b\w/g, (letter) => letter.toUpperCase()),
      );
  if (readable.length === 0) return message;
  return `${message} Missing required facts: ${readable.join(", ")}.`;
}

const ALL = "__new__";
const QUALIFICATION_APPROVAL_GUIDANCE: Record<string, string> = {
  official_source_unavailable: "Official qualification source is temporarily unavailable. Retry approval; nothing was published.",
  changed_cohort: "Verified official fees or intakes differ from staging. Preview the current award cohort before approval.",
  unverified_page: "Official qualification evidence could not be verified. Review the source before retrying; no cohort change is confirmed.",
  invalid_stored_scope: "Stored qualification scope is invalid. Review and refresh staged evidence before approval.",
};
type ApprovalFailure = { id: number; error: string; reasonCode?: string; attemptedAt?: string; evidenceKey?: string };

function approvalEvidenceKey(course: StagedCourse): string {
  const { lastQualificationApproval: _guidance, ...evidence } = course;
  return JSON.stringify(evidence);
}

function rowApprovalFailures(course: StagedCourse, failures: ApprovalFailure[]): ApprovalFailure[] {
  // The returned Review rows are the authorized continuation-chain scope.
  // Each diagnostic belongs to its row's own job, not the chain's newest job.
  if (!["pending", "review_ready"].includes(course.status)) return [];
  const saved = course.lastQualificationApproval;
  if (saved && saved.rowId === course.id && saved.jobId === course.scrapeJobId
    && saved.universityId === course.universityId
    && Object.hasOwn(QUALIFICATION_APPROVAL_GUIDANCE, saved.reasonCode)
    && Number.isFinite(Date.parse(saved.attemptedAt))) {
    return [{ id: course.id, reasonCode: saved.reasonCode,
      error: QUALIFICATION_APPROVAL_GUIDANCE[saved.reasonCode], attemptedAt: saved.attemptedAt }];
  }
  return failures.filter(failure => failure.id === course.id && failure.evidenceKey === approvalEvidenceKey(course));
}

/**
 * Infer the likely country from a university URL's TLD/ccTLD.
 * Returns the country name string, or "" when no pattern matches
 * (so the field is never erroneously pre-filled for unknown TLDs).
 */
function detectCountryFromUrl(url: string): string {
  try {
    const hostname = new URL(url.startsWith("http") ? url : `https://${url}`).hostname.toLowerCase();
    if (/\.(edu|ac)\.au$/.test(hostname) || /\.edu\.au$/.test(hostname) || /\.com\.au$/.test(hostname)) return "Australia";
    if (/\.(ac|co|org|net|sch)\.uk$/.test(hostname) || /\.ac\.uk$/.test(hostname)) return "United Kingdom";
    if (/\.(ac|co|org)\.nz$/.test(hostname)) return "New Zealand";
    if (/\.(ac|co|org)\.sg$/.test(hostname)) return "Singapore";
    if (/\.(ac|co)\.in$/.test(hostname)) return "India";
    if (/\.(ac|ca)\.ca$/.test(hostname) || /\.ca$/.test(hostname)) return "Canada";
    if (/\.edu\.my$/.test(hostname)) return "Malaysia";
    if (/\.edu\.hk$/.test(hostname) || /\.ac\.hk$/.test(hostname)) return "Hong Kong";
    if (/\.ac\.jp$/.test(hostname) || /\.ed\.jp$/.test(hostname)) return "Japan";
    if (/\.edu\.cn$/.test(hostname) || /\.ac\.cn$/.test(hostname)) return "China";
    if (/\.edu\.au$/.test(hostname)) return "Australia";
    // Plain .edu is almost always US
    if (/\.edu$/.test(hostname)) return "United States";
  } catch {
    // malformed URL — silently ignore
  }
  return "";
}

type UniLite = { id: number; name: string; scrapeUrl?: string | null };

interface FixIssue {
  field: string;
  label: string;
  missing: number;
  confirmed_unpublished?: number;
  total: number;
  current_pct: number;
  expected_fill_pct: number;
}
function actionableMissing(issue: FixIssue): number {
  return issue.field === "duration"
    ? Math.max(0, issue.missing - (issue.confirmed_unpublished ?? 0))
    : issue.missing;
}
interface FixAnalysis {
  total: number;
  courses_with_url: number;
  issues: FixIssue[];
}
interface FixResults {
  smart?: boolean;
  courseResults?: BulkFixJob["results"];
  attempted?: number;
  notAttempted?: number;
  alreadyResolved?: number;
  total: number;
  updated: number;
  skipped: number;
  errors: number;
  noProgressResults: Array<{
    id: number;
    courseName?: string | null;
    reason?: string;
  }>;
  failedResults: Array<{
    id: number;
    courseName?: string | null;
    error?: string;
    checkedUrl?: string | null;
  }>;
  valueUpdatedFields: string[];
  provenanceOnlyFields: string[];
  beforeIssues: FixIssue[];
  afterIssues: FixIssue[];
  afterAnalysisComplete: boolean;
  requestedFields: string[];
}
interface BulkFixJob {
  createdAt?: string | null;
  smart?: boolean;
  universityId?: number;
  attempted?: number;
  notAttempted?: number;
  alreadyResolved?: number;
  skipped?: number;
  jobId: string;
  sourceJobId: string | null;
  targetFields: string[];
  status: string;
  total: number;
  queued: number;
  running: number;
  completed: number;
  noProgress: number;
  /** Official page not read within its time budget: unchecked, not failed. */
  sourceUnchecked?: number;
  failed: number;
  processed: number;
  results: Array<{
    id: number;
    course_name?: string | null;
    ok: boolean;
    outcome: "completed" | "no_progress" | "failed" | "skipped" | "already_resolved";
    target_fields?: string[];
    resolved_fields?: string[];
    unresolved_fields?: string[];
    unsupported_fields?: string[];
    attempted?: boolean;
    reason_code?: string;
    next_action?: string;
    recovery_reason_code?: string;
    english_gap?: { category: EnglishSourceGapCategory; checked_url?: string | null; message?: string } | null;
    updated_fields?: string[];
    refreshed_evidence_fields?: string[];
    all_updated_fields?: string[];
    all_refreshed_evidence_fields?: string[];
    extraction_passes?: number;
    ai_provider?: string;
    reason?: string;
    error?: string;
  }>;
  errorMessage: string | null;
}

const isCompletedFixStatus = (status: string) =>
  status === "completed" || status === "completed_with_errors";

const UNVERIFIED_FIX_REASONS = new Set([
  "initial_analysis_failed", "post_analysis_failed", "course_changed_during_fix",
]);

export function smartFixReportPrefill(
  row: BulkFixJob["results"][number],
  course: { courseName: string; courseWebsite?: string | null },
): CourseReportPrefillCourse {
  const fields = row.unresolved_fields ?? row.target_fields ?? [];
  return {
    courseName: course.courseName,
    courseUrl: course.courseWebsite,
    fields: Array.from(new Set(fields.map((field) =>
      field === "duration" ? "duration" as const
        : field.startsWith("ielts") || field === "english_requirements" ? "english" as const : "other" as const,
    ))),
    description: `Smart Fix: ${course.courseName}. Please verify these unresolved fields using the exact official source: ${fields.map((field) => FIX_FIELD_LABELS[field] ?? field).join(", ")}.`,
  };
}

/** IDs of every row in a displayed group that has an English source gap. */
export function englishGapGroupIds(courses: StagedCourse[]): number[] {
  return groupLegacyCampusRows(courses)
    .filter((group) => group.members.some((member) => parseEnglishSourceGap(member.scrapeWarnings)))
    .flatMap((group) => group.ids);
}

export function englishSourceGapReportPrefill(
  course: Pick<StagedCourse, "courseName" | "courseWebsite">,
  gap: EnglishSourceGap,
): CourseReportPrefillCourse {
  return {
    courseName: course.courseName,
    courseUrl: course.courseWebsite,
    fields: ["english"],
    description: `English requirements for ${course.courseName} could not be verified (${gap.label.toLowerCase()}${gap.checkedUrl ? `; checked ${gap.checkedUrl}` : ""}). Please supply the exact official page that publishes this course's IELTS requirements.`,
  };
}

export function durationReportPrefill(course: Pick<StagedCourse, "courseName" | "courseWebsite">): CourseReportPrefillCourse {
  return {
    courseName: course.courseName,
    courseUrl: course.courseWebsite,
    fields: ["duration"],
    description: `New official evidence for ${course.courseName}: please recheck the unpublished duration against the supplied course URL.`,
  };
}

export function SmartFixDetails({ result, onReport }: {
  result: Pick<FixResults, "courseResults" | "attempted" | "notAttempted" | "alreadyResolved" | "updated" | "afterAnalysisComplete" | "afterIssues" | "requestedFields">;
  onReport?: (row: BulkFixJob["results"][number]) => void;
}) {
  const rows = result.courseResults ?? [];
  const reasons: Record<string, string> = {
    course_not_found: "Course no longer exists",
    unsupported_targets: "Selected fields have no supported automatic check",
    already_resolved: "No unresolved selected issues at start",
    budget_exhausted: "Recovery time budget exhausted",
    missing_official_url: "No saved official course URL",
    source_recovery_failed: "Official-source recovery failed",
    unresolved_after_official_recovery: "Selected issues remain after official-source recovery",
    issues_resolved: "Selected issues resolved",
    correction_requires_review: "Correction needs manual source review",
    requested_values_updated: "Requested field values saved; missing-issue checks are separate",
    confirmed_unpublished: "Duration verified as not published — supply a new official URL to recheck",
    initial_analysis_failed: "Initial issue analysis failed — resolution unverified; recheck",
    post_analysis_failed: "Post-fix analysis failed — changes may be saved; resolution unverified; recheck",
    course_changed_during_fix: "Course changed during repair — resolution unverified; recheck",
  };
  const groups = new Map<string, typeof rows>();
  for (const row of rows) {
    const changed = fixFieldChanges([row], result.requestedFields).valueUpdated > 0;
    const state = row.attempted === false ? "Not attempted" : row.outcome === "failed" ? "Failed" : changed ? "Field values corrected" : row.outcome === "no_progress" ? "Attempted — unchanged" : row.attempted ? "Attempted" : "Attempt status unavailable";
    const reason = reasons[row.reason_code ?? ""] ?? row.reason ?? row.error ?? row.reason_code ?? "No detailed reason supplied";
    const key = `${state}: ${reason}`;
    groups.set(key, [...(groups.get(key) ?? []), row]);
  }
  const remaining = result.afterIssues.filter((issue) => result.requestedFields.includes(issue.field)).reduce((sum, issue) => sum + actionableMissing(issue), 0);
  const fieldList = (fields?: string[]) => fields?.length ? fields.map((field) => FIX_FIELD_LABELS[field] ?? field).join(", ") : "None reported";
  return (
    <div className="space-y-3 text-sm" data-testid="smart-fix-details">
      <div className="flex flex-wrap gap-x-3 gap-y-1">
        <FixFieldCounts results={rows} requested={result.requestedFields} />
      </div>
      <p>{result.updated} courses with at least one issue resolved — not necessarily all issues.</p>
      <p>{result.attempted ?? rows.filter((row) => row.attempted).length} attempted · {result.notAttempted ?? rows.filter((row) => row.attempted === false).length} not attempted · {result.alreadyResolved ?? 0} already resolved at start</p>
      <p>{result.afterAnalysisComplete ? `${remaining} selected issues remaining in fresh analysis` : "Remaining issues could not be verified. Refresh and review again."}</p>
      <p className="text-muted-foreground">Nothing is published automatically. Review values and sources before accepting changes.</p>
      {Array.from(groups, ([reason, courses]) => (
        <details key={reason} className="rounded border p-2">
          <summary className="cursor-pointer" data-testid={`smart-reason-${courses[0].id}`}>{reason} ({courses.length})</summary>
          <div className="max-h-60 overflow-y-auto space-y-3 pt-2">
            {courses.map((row) => (
              <div key={row.id} className="border-t pt-2" data-testid={`smart-course-${row.id}`}>
                <p className="font-medium">{row.course_name ?? `Course ${row.id}`}</p>
                <p>Target fields: {fieldList(row.target_fields)}</p>
                <p>Resolved: {UNVERIFIED_FIX_REASONS.has(row.reason_code ?? "") ? "Not verified — recheck this course" : fieldList(row.resolved_fields)}</p>
                <p>Unresolved: {fieldList(row.unresolved_fields)}</p>
                {UNVERIFIED_FIX_REASONS.has(row.reason_code ?? "") && !!row.updated_fields?.length && (
                  <p>Saved value changes (not verified as issue resolution): {fieldList(row.updated_fields)}</p>
                )}
                {!!row.unsupported_fields?.length && <p>Unsupported automatic checks: {fieldList(row.unsupported_fields)}</p>}
                {(row.error || row.reason) && <p>{row.error ?? row.reason}</p>}
                {row.recovery_reason_code && <p>Recovery: {row.recovery_reason_code.replaceAll("_", " ")}</p>}
                {row.english_gap && (
                  <p data-testid={`smart-english-gap-${row.id}`}>
                    English source: {ENGLISH_SOURCE_GAP_LABELS[row.english_gap.category]?.label ?? row.english_gap.category}
                    {row.english_gap.checked_url && <> — <a className="underline" href={row.english_gap.checked_url} target="_blank" rel="noopener noreferrer">official page checked</a></>}
                  </p>
                )}
                {onReport && row.next_action === "report_official_url" && (
                  <Button type="button" variant="outline" size="sm" data-testid={`report-smart-course-${row.id}`} onClick={() => onReport(row)}>Report official URL</Button>
                )}
              </div>
            ))}
          </div>
        </details>
      ))}
    </div>
  );
}

const FORCEABLE_FIX_FIELDS = [
  { field: "international_fee", label: "International Fee" },
  { field: "course_location", label: "Course Location" },
  { field: "english_requirements", label: "English Requirements" },
  { field: "intake_months", label: "Intake" },
] as const;

export function annualFeeEquivalentForDisplay(
  fee: number,
  duration: number | null,
  durationTerm: string | null,
): number | null {
  if (!duration || duration <= 0) return null;
  const term = (durationTerm || "year").toLowerCase();
  const years = term.includes("month") ? duration / 12
    : term.includes("week") ? duration / 52
    : term.includes("semester") || term.includes("trimester") ? duration / 2
    : duration;
  return years >= 1 ? Math.round(fee / years) : null;
}

function requiresEnglishVerification(fields: string[] = []): boolean {
  return fields.some((field) => field === "english_requirements" || /^(?:ielts|pte|toefl)_/.test(field));
}

export function getFixResultHeading(result: {
  smart?: boolean;
  courseResults?: BulkFixJob["results"];
  total: number;
  updated: number;
  skipped: number;
  errors: number;
  beforeIssues?: FixIssue[];
  afterIssues?: FixIssue[];
  afterAnalysisComplete?: boolean;
  requestedFields?: string[];
  valueUpdatedFields?: string[];
}): string {
  // An empty missing-value analysis cannot establish official verification.
  // In particular, populated IELTS numbers can still lack selected source proof.
  if (!result.smart && requiresEnglishVerification(result.requestedFields)
      && result.courseResults?.some((row) => row.outcome === "no_progress")) {
    const corrected = fixFieldChanges(result.courseResults, result.requestedFields).valueUpdated;
    if (corrected > 0) {
      return result.errors > 0 || unchangedFixResults(result.courseResults, result.requestedFields).length > 0
        ? "Partially successful" : "Field values corrected";
    }
    return result.updated > 0 ? "Partially successful" : result.errors > 0 ? "Failed" : "No progress";
  }
  if (result.smart) {
    if (result.courseResults?.some((row) => UNVERIFIED_FIX_REASONS.has(row.reason_code ?? ""))) return "Resolution not verified";
    if (!result.afterAnalysisComplete) return "Resolution not verified";
    const resolved = result.beforeIssues?.length
      ? result.beforeIssues.reduce((sum, issue) => {
          const after = result.afterIssues?.find((candidate) => candidate.field === issue.field);
          // Verification of nonpublication is evidence, not a newly extracted number.
          return sum + issue.missing - (after?.missing ?? 0);
        }, 0)
      : (result.courseResults ?? []).reduce((sum, row) => sum + (row.resolved_fields ?? []).filter(
          (field) => field !== "duration" || !(result.afterIssues ?? []).some(
            (issue) => issue.field === "duration" && (issue.confirmed_unpublished ?? 0) > 0,
          ),
        ).length, 0);
    const remaining = (result.afterIssues ?? []).filter((issue) => result.requestedFields?.includes(issue.field)).reduce((sum, issue) => sum + actionableMissing(issue), 0);
    const unpublishedDuration = (result.afterIssues ?? []).some((issue) => issue.field === "duration"
      && result.requestedFields?.includes("duration") && (issue.confirmed_unpublished ?? 0) > 0);
    const unsupported = (result.courseResults ?? []).some((row) => row.unsupported_fields?.length);
    if (resolved <= 0) {
      const corrected = fixFieldChanges(result.courseResults ?? [], result.requestedFields).valueUpdated;
      if (corrected > 0) return remaining || unsupported || result.errors ? "Partially successful" : "Field values corrected";
      return result.errors > 0 ? "Failed" : "No progress";
    }
    return remaining || unpublishedDuration || unsupported || result.errors ? "Partially successful" : "Successful";
  }
  if (result.afterAnalysisComplete && result.beforeIssues?.length) {
    const beforeMissing = result.beforeIssues.reduce((sum, issue) => sum + issue.missing, 0);
    const afterMissing = result.beforeIssues.reduce(
      (sum, issue) => sum + (result.afterIssues?.find((after) => after.field === issue.field)?.missing ?? 0),
      0,
    );
    if (afterMissing >= beforeMissing) return "No progress";
    if (afterMissing === 0 && result.errors === 0) return "Successful";
    return "Partially successful";
  }
  if (result.afterAnalysisComplete && result.requestedFields?.length) {
    const remainingRequested = (result.afterIssues ?? []).reduce(
      (sum, issue) => sum + (
        result.requestedFields?.includes(issue.field) ? issue.missing : 0
      ),
      0,
    );
    if (remainingRequested > 0) {
      const requestedValueChanged = (result.valueUpdatedFields ?? []).some(
        (field) => isRequestedFixField(field, result.requestedFields ?? []),
      );
      return requestedValueChanged ? "Partially successful" : "No progress";
    }
    if (result.errors === 0) return "Successful";
    return "Partially successful";
  }
  if (result.errors === 0 && result.updated === result.total && result.skipped === 0) {
    return "Successful";
  }
  if (result.updated === 0 && result.skipped > 0 && result.errors === 0) {
    return "No progress";
  }
  if (result.updated > 0) {
    return "Partially successful";
  }
  return "Failed";
}

const FIX_FIELD_LABELS: Record<string, string> = {
  ielts_overall: "IELTS",
  international_fee: "International Fee",
  course_location: "Location",
  study_mode: "Study Mode",
  duration: "Duration",
  intake_months: "Intakes",
  academic_level: "Academic Level",
  academic_score: "Academic Score",
  score_type: "Academic Score Type",
  other_requirement: "Entry Requirements",
  requirement_status: "Requirement Verification",
  course_name: "Course Name",
};

const FIX_FIELD_GROUPS: Record<string, string> = {
  currency: "international_fee",
  fee_term: "international_fee",
  fee_year: "international_fee",
  ielts_overall: "english_requirements",
  ielts_reading: "english_requirements",
  ielts_writing: "english_requirements",
  ielts_speaking: "english_requirements",
  ielts_listening: "english_requirements",
  pte_overall: "english_requirements",
  pte_reading: "english_requirements",
  pte_writing: "english_requirements",
  pte_speaking: "english_requirements",
  pte_listening: "english_requirements",
  toefl_overall: "english_requirements",
  toefl_reading: "english_requirements",
  toefl_writing: "english_requirements",
  toefl_speaking: "english_requirements",
  toefl_listening: "english_requirements",
  cambridge_overall: "english_requirements",
  duolingo_overall: "english_requirements",
};

export function isRequestedFixField(field: string, requestedFields: string[]): boolean {
  if (field === "requirement_status") {
    return requestedFields.some((requested) =>
      ["academic_level", "academic_score", "score_type", "other_requirement", "english_requirements"]
        .includes(requested),
    );
  }
  return requestedFields.includes(field)
    || requestedFields.includes(FIX_FIELD_GROUPS[field]);
}

function UniversityCombobox({
  value,
  onChange,
  universities,
  disabled,
}: {
  value: string;
  onChange: (val: string) => void;
  universities: UniLite[];
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);
  const selected = value && value !== ALL ? universities.find((u) => String(u.id) === value) : null;
  const label = value === ALL ? "+ Create New University" : selected ? selected.name : "Select university...";

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return universities;
    return universities.filter((u) => u.name.toLowerCase().includes(q));
  }, [universities, search]);

  useEffect(() => {
    if (open) {
      setSearch("");
      setTimeout(() => inputRef.current?.focus(), 0);
    }
  }, [open]);

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          role="combobox"
          aria-expanded={open}
          disabled={disabled}
          className="bg-white h-9 w-full justify-between font-normal"
        >
          <span className={`truncate ${!selected && value !== ALL ? "text-muted-foreground" : ""}`}>{label}</span>
          <ChevronsUpDown className="ml-2 h-4 w-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent className="p-0 w-[--radix-popover-trigger-width] min-w-[280px]" align="start">
        <div className="flex flex-col">
          <div className="flex items-center border-b px-3 py-2">
            <Search className="mr-2 h-4 w-4 shrink-0 opacity-50" />
            <input
              ref={inputRef}
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search universities..."
              className="flex h-7 w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
            />
          </div>
          <div className="max-h-[300px] overflow-y-auto p-1">
            <button
              type="button"
              onClick={() => { onChange(ALL); setOpen(false); }}
              className="flex w-full items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent hover:text-accent-foreground"
            >
              <span className="text-blue-600 font-medium">+ Create New University</span>
            </button>
            {filtered.length === 0 && search.trim() && (
              <div className="py-6 text-center text-sm text-muted-foreground">No university found.</div>
            )}
            {filtered.map((u) => (
              <button
                key={u.id}
                type="button"
                onClick={() => { onChange(String(u.id)); setOpen(false); }}
                className="flex w-full items-center rounded-sm px-2 py-1.5 text-sm hover:bg-accent hover:text-accent-foreground"
              >
                <span className="truncate">{u.name}</span>
                {u.scrapeUrl && <span className="ml-2 text-green-600 text-xs">(saved)</span>}
              </button>
            ))}
          </div>
        </div>
      </PopoverContent>
    </Popover>
  );
}
const MAX_SCRAPE_LOG_LINES = 800;
const SCRAPE_POLL_BASE_DELAY_MS = 1500;
const SCRAPE_POLL_MAX_DELAY_MS = 10000;
const SCRAPE_POLL_TIMEOUT_MS = 360000;
const SCRAPE_POLL_WARNING_AFTER_FAILURES = 4;
const SCRAPE_POLL_WARNING_AFTER_IDLE_MS = 120000;

export function visibleScrapeStatus(status: string, errors: number | null | undefined): string {
  return status === "completed" && (errors ?? 0) > 0
    ? "completed_with_errors"
    : status;
}

function statusBadge(status: string, errors?: number | null) {
  status = visibleScrapeStatus(status, errors);
  if (status === "completed") return <Badge className="bg-green-100 text-green-700 border-green-200">Completed</Badge>;
  if (status === "completed_with_errors") return <Badge className="bg-amber-100 text-amber-700 border-amber-200">Completed (Errors)</Badge>;
  if (status === "queued") return <Badge className="bg-slate-100 text-slate-700 border-slate-200">Queued</Badge>;
  if (status === "running") return <Badge className="bg-blue-100 text-blue-700 border-blue-200">Running</Badge>;
  return <Badge variant="secondary">{status}</Badge>;
}

function fmtDate(s: string) {
  return new Date(s).toLocaleString("en-AU", { day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

function EvidenceDialogContent({ reviewDetail }: { reviewDetail: CourseReviewPayload }) {
  const [hideSuppressed, setHideSuppressed] = useState(true);

  const allFieldKeys = Array.from(new Set(reviewDetail.evidence.map((item) => item.fieldKey)));

  // A field is suppressed when no item was actually selected/used AND it ended
  // up empty on the course record (negative-suppression or coherence gate fired).
  const suppressedFields = new Set(
    allFieldKeys.filter((fieldKey) => {
      const items = reviewDetail.evidence.filter((i) => i.fieldKey === fieldKey);
      const hasWinner = items.some((i) => i.selected || i.decisionStatus === "selected");
      return !hasWinner;
    })
  );

  const fieldKeys = hideSuppressed
    ? allFieldKeys.filter((k) => !suppressedFields.has(k))
    : allFieldKeys;

  const suppressedCount = suppressedFields.size;

  return (
    <div className="space-y-5 text-sm">
      {/* Course header */}
      <div className="flex flex-wrap gap-4 items-start justify-between">
        <div>
          <div className="font-semibold text-base">{reviewDetail.course.courseName}</div>
          <div className="text-muted-foreground text-xs mt-0.5">
            Eligibility: <span className="font-medium">{reviewDetail.course.eligibilityStatus || "unknown"}</span>
            {reviewDetail.course.eligibilityReason ? ` — ${reviewDetail.course.eligibilityReason}` : ""}
          </div>
        </div>
        <div className="flex flex-col items-end gap-2">
          <div className="text-xs text-muted-foreground">{allFieldKeys.length} field{allFieldKeys.length !== 1 ? "s" : ""} with evidence</div>
          {suppressedCount > 0 && (
            <label className="flex items-center gap-1.5 cursor-pointer select-none">
              <input
                type="checkbox"
                checked={!hideSuppressed}
                onChange={() => setHideSuppressed((v) => !v)}
                className="w-3.5 h-3.5 accent-slate-500 shrink-0"
              />
              <span className="text-[11px] text-slate-500">
                Show {suppressedCount} suppressed field{suppressedCount === 1 ? "" : "s"}
              </span>
            </label>
          )}
        </div>
      </div>

      {/* Conflicts */}
      {reviewDetail.conflicts.length > 0 && (
        <div className="rounded border border-amber-200 bg-amber-50 p-3">
          <div className="font-medium text-amber-800 mb-2 text-xs uppercase tracking-wide">Conflicts</div>
          <div className="space-y-1">
            {reviewDetail.conflicts.map((conflict) => (
              <div key={conflict.id} className="text-xs text-amber-900">
                <span className="font-medium">{conflict.fieldKey}</span>: {conflict.valueA || "—"} vs {conflict.valueB || "—"}
                {conflict.reason ? ` — ${conflict.reason}` : ""}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Per-field evidence cards */}
      <div className="space-y-3">
        {fieldKeys.map((fieldKey) => {
          const items = reviewDetail.evidence.filter((item) => item.fieldKey === fieldKey);
          const sorted = [...items].sort((a, b) => {
            if (a.selected && !b.selected) return -1;
            if (!a.selected && b.selected) return 1;
            if (a.decisionStatus === "selected" && b.decisionStatus !== "selected") return -1;
            if (a.decisionStatus !== "selected" && b.decisionStatus === "selected") return 1;
            return (b.confidence ?? 0) - (a.confidence ?? 0);
          });
          const winner = sorted.find(i => i.selected || i.decisionStatus === "selected") ?? sorted[0];
          const hasManySources = sorted.length > 1;

          return (
            <div key={fieldKey} className="rounded border overflow-hidden">
              <div className="flex items-center justify-between px-3 py-2 bg-slate-100 border-b">
                <span className="font-mono text-xs font-semibold text-slate-700">{fieldKey}</span>
                <div className="flex items-center gap-2">
                  {hasManySources && (
                    <span className="text-[10px] text-muted-foreground">{sorted.length} sources</span>
                  )}
                  <span className="font-semibold text-sm text-slate-900">
                    {winner?.candidateValue ?? "—"}
                  </span>
                </div>
              </div>

              <div className="divide-y">
                {sorted.map((item) => {
                  const isWinner = item.selected || item.decisionStatus === "selected";
                  const isSuperseded = item.decisionStatus === "superseded";
                  const confPct = typeof item.confidence === "number" ? Math.round(item.confidence * 100) : null;
                  const methodLabel = (item.extractionMethod || "unknown").replace(/_/g, " ");
                  const sourceLabel = item.pageType ?? "";

                  return (
                    <div
                      key={item.id}
                      className={`px-3 py-2 text-xs ${isWinner ? "bg-green-50" : isSuperseded ? "bg-slate-50 opacity-60" : "bg-white"}`}
                    >
                      <div className="flex flex-wrap items-center gap-2 mb-1">
                        {isWinner ? (
                          <Badge className="text-[10px] bg-green-600 text-white border-0">✓ used</Badge>
                        ) : isSuperseded ? (
                          <Badge variant="outline" className="text-[10px] text-slate-400 border-slate-300">superseded</Badge>
                        ) : (
                          <Badge variant="outline" className="text-[10px]">{item.decisionStatus || "review"}</Badge>
                        )}

                        <span className={`font-medium ${isSuperseded ? "text-slate-400 line-through" : "text-slate-700"}`}>
                          {methodLabel}
                        </span>
                        {sourceLabel && <span className="text-muted-foreground">{sourceLabel}</span>}

                        {confPct !== null && (
                          <div className="flex items-center gap-1 ml-auto">
                            <div className="w-16 h-1.5 rounded-full bg-slate-200 overflow-hidden">
                              <div
                                className={`h-full rounded-full ${confPct >= 80 ? "bg-green-500" : confPct >= 60 ? "bg-yellow-400" : "bg-red-400"}`}
                                style={{ width: `${confPct}%` }}
                              />
                            </div>
                            <span className={`text-[10px] font-mono ${confPct >= 80 ? "text-green-700" : confPct >= 60 ? "text-yellow-700" : "text-red-600"}`}>
                              {confPct}%
                            </span>
                          </div>
                        )}
                      </div>

                      <div className={`font-semibold ${isSuperseded ? "text-slate-400 line-through" : isWinner ? "text-green-900" : "text-slate-800"}`}>
                        {item.candidateValue ?? "—"}
                      </div>

                      {item.snippet && (
                        <div className="text-muted-foreground mt-0.5 text-[11px] leading-snug">{item.snippet}</div>
                      )}

                      {item.sourceUrl && (
                        <a
                          className="text-blue-500 hover:underline break-all text-[11px] mt-0.5 block"
                          href={item.sourceUrl}
                          target="_blank"
                          rel="noreferrer"
                        >
                          {item.sourceUrl}
                        </a>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function ScrapingPage({ initialReviewState }: { initialReviewState?: ScrapingInitialReviewState }) {
  const { toast } = useToast();
  const [jobs, setJobs] = useState<ImportJob[]>([]);
  const [importPage, setImportPage] = useState(1);
  const [importPageSize, setImportPageSize] = useState(25);
  const [uniStats, setUniStats] = useState<UniStat[]>([]);
  const [uniCoveragePage, setUniCoveragePage] = useState(1);
  const [uniCoveragePageSize, setUniCoveragePageSize] = useState(25);
  const [loadingJobs, setLoadingJobs] = useState(true);

  const [scrapeUrls, setScrapeUrls] = useState<string[]>([""]);
  const [selectedUni, setSelectedUni] = useState(
    initialReviewState ? String(initialReviewState.universityId) : "",
  );
  const [newUniName, setNewUniName] = useState("");
  const [newUniCountry, setNewUniCountry] = useState("");
  const [newUniCity, setNewUniCity] = useState("");
  const [scraping, setScraping] = useState(false);
  const [scrapeLogs, setScrapeLogs] = useState<ScrapeLog[]>([]);
  const [scrapeResult, setScrapeResult] = useState<ScrapeLog | null>(null);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [urlQueueProgress, setUrlQueueProgress] = useState<{ current: number; total: number } | null>(null);
  const [scrapeStartTime, setScrapeStartTime] = useState<number | null>(null);
  // `now` ticks every second while a scrape is running so the "(Xs elapsed)"
  // counter updates live instead of only when the status poll fires
  // (which is every 5s, and gets throttled to >1min on background tabs).
  const [now, setNow] = useState<number>(() => Date.now());
  const urlQueueRef = useRef<string[]>([]);
  const uniBodyRef = useRef<Record<string, unknown>>({});
  const logIndexRef = useRef(0);
  const logRef = useRef<HTMLDivElement>(null);
  const pollRef = useRef<number | null>(null);
  const pollFailureCountRef = useRef(0);
  const pollInFlightRef = useRef(false);
  const pollWarningShownRef = useRef(false);
  const pollLastSuccessAtRef = useRef(Date.now());
  const pollRequestTimeoutRef = useRef<number | null>(null);
  const submittingRef = useRef(false);

  // ── Multi-slot state ──────────────────────────────────────────────────────
  const [slotIds, setSlotIds] = useState<number[]>(() => {
    // Slot IDs are stable persistence identities, not grid positions. Restore
    // slot 0 plus only IDs that actually have a saved job so gaps left by
    // removed cards cannot clone a neighboring card's session state.
    const restored = new Set<number>([0]);
    for (let i = 0; i < 8; i++) {
      if (sessionStorage.getItem(`scrape_slot_${i}_jobId`)) restored.add(i);
    }
    return [...restored].sort((a, b) => a - b);
  });
  const [slotServerJobs, setSlotServerJobs] = useState<Record<number, { jobId: string; startedAt?: string | null; status?: string | null }>>({});

  type UniversityScrapeResult = {
    universityId: number;
    universityName: string;
    latestJobId: string | null;
    latestStatus: string | null;
    latestStartedAt: string | null;
    latestCompletedAt: string | null;
    pendingCount: number;
    heldCount: number;
    excludedCount: number;
    tbcCount: number;
  };
  const [universityResults, setUniversityResults] = useState<UniversityScrapeResult[]>([]);
  const [universityResultsPage, setUniversityResultsPage] = useState(1);
  const UNIVERSITY_RESULTS_PAGE_SIZE = 10;
  const fetchUniversityResults = useCallback(() => {
    fetch("/api/scrape/university-results", { cache: "no-store", credentials: "include" })
      .then((r) => (r.ok ? r.json() : null))
      .then((data: { results?: UniversityScrapeResult[] } | null) => {
        if (data?.results) setUniversityResults(data.results);
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    fetchUniversityResults();
    const timer = window.setInterval(fetchUniversityResults, 15000);
    return () => window.clearInterval(timer);
  }, [fetchUniversityResults]);

  // Cross-browser / cross-device / post-deploy hydration: attach active AND
  // undismissed finished scrapes from /api/scrape/slots so finished university
  // slots stay visible (counts, logs, Scrape Assistant, Review button) until
  // the user explicitly dismisses them.
  useEffect(() => {
    let cancelled = false;
    let inFlight = false;

    const syncActiveSlots = () => {
      if (cancelled || inFlight) return;
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      inFlight = true;
      fetch("/api/scrape/slots", { cache: "no-store", credentials: "include" })
        .then((r) => (r.ok ? r.json() : null))
        .then((data: { slots?: Array<{ id?: string; jobId?: string; runtimeJobId?: string; status?: string; startedAt?: string | null }>; activeJobs?: Array<{ id?: string; jobId?: string; runtimeJobId?: string; status?: string; startedAt?: string | null }> } | null) => {
          const rawList = data?.slots ?? data?.activeJobs ?? [];
          if (cancelled || !rawList.length) return;
          const serverActive = rawList
            .map((j) => ({ jobId: j.runtimeJobId ?? j.jobId ?? j.id ?? "", startedAt: j.startedAt ?? null, status: j.status ?? null }))
            .filter((j) => Boolean(j.jobId));
          if (!serverActive.length) return;

          const existingByJob = new Map<string, number>();
          const usedSlots = new Set<number>();
          for (let i = 0; i < 8; i++) {
            const jid = sessionStorage.getItem(`scrape_slot_${i}_jobId`);
            if (jid) {
              existingByJob.set(jid, i);
              usedSlots.add(i);
            }
          }

          const assigned: Record<number, { jobId: string; startedAt?: string | null; status?: string | null }> = {};
          const neededSlots = new Set<number>();
          for (const item of serverActive) {
            const existingSlot = existingByJob.get(item.jobId);
            if (existingSlot !== undefined) {
              assigned[existingSlot] = item;
              neededSlots.add(existingSlot);
              continue;
            }
            const freeSlot = Array.from({ length: 8 }, (_, i) => i).find((i) => !usedSlots.has(i));
            if (freeSlot === undefined) break;
            usedSlots.add(freeSlot);
            sessionStorage.setItem(`scrape_slot_${freeSlot}_jobId`, item.jobId);
            if (item.startedAt) {
              const ms = Date.parse(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(item.startedAt) ? item.startedAt : `${item.startedAt}Z`);
              if (Number.isFinite(ms)) sessionStorage.setItem(`scrape_slot_${freeSlot}_startTime`, String(ms));
            }
            assigned[freeSlot] = item;
            neededSlots.add(freeSlot);
          }

          if (Object.keys(assigned).length > 0) {
            setSlotServerJobs((prev) => {
              let changed = false;
              const next = { ...prev };
              for (const [k, v] of Object.entries(assigned)) {
                const num = Number(k);
                if (prev[num]?.jobId !== v.jobId || prev[num]?.startedAt !== v.startedAt) {
                  next[num] = v;
                  changed = true;
                }
              }
              return changed ? next : prev;
            });
            setSlotIds((prev) => {
              const merged = new Set<number>(prev);
              for (const id of neededSlots) merged.add(id);
              if (merged.size === prev.length) return prev;
              return [...merged].sort((a, b) => a - b);
            });
          }
        })
        .catch(() => {})
        .finally(() => { inFlight = false; });
    };

    syncActiveSlots();
    const timer = window.setInterval(syncActiveSlots, 8000);
    const onFocus = () => syncActiveSlots();
    const onVis = () => {
      if (document.visibilityState === "visible") syncActiveSlots();
    };
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onVis);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, []);

  const addSlot = useCallback(() => {
    setSlotIds((prev) => {
      if (prev.length >= 8) return prev;
      const nextId = Array.from({ length: 8 }, (_, i) => i).find(
        (candidate) => !prev.includes(candidate),
      );
      return nextId === undefined ? prev : [...prev, nextId];
    });
  }, []);

  const removeSlot = useCallback((id: number) => {
    // Persist explicit slot dismissal server-side so it stays dismissed across
    // refreshes and deploys without deleting or modifying any course data.
    const dismissedJobId = sessionStorage.getItem(`scrape_slot_${id}_jobId`) || slotServerJobs[id]?.jobId;
    if (dismissedJobId) {
      fetch(`/api/scrape/slots/${encodeURIComponent(dismissedJobId)}/dismiss`, {
        method: "POST",
        credentials: "include",
      }).catch(() => {});
    }
    sessionStorage.removeItem(`scrape_slot_${id}_jobId`);
    sessionStorage.removeItem(`scrape_slot_${id}_startTime`);
    setSlotServerJobs((prev) => {
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
    setSlotIds((prev) => {
      const remaining = prev.filter((s) => s !== id);
      return remaining.length > 0 ? remaining : [0];
    });
  }, [slotServerJobs]);

  const [stagedCourses, setStagedCourses] = useState<StagedCourse[]>(
    () => (initialReviewState?.courses ?? []).map((course) => normalizeStagedCourse(course)),
  );
  const stagedCoursesRef = useRef(stagedCourses);
  const [englishGapOnly, setEnglishGapOnly] = useState(false);
  const campusLoadBusy = useRef(false);
  const campusRequest = useRef<{ jobId: string; controller: AbortController } | null>(null);
  useEffect(() => () => { campusRequest.current?.controller.abort(); }, []);
  const [campusProgress, setCampusProgress] = useState<{ done: number; total: number } | null>(null);
  useEffect(() => { stagedCoursesRef.current = stagedCourses; }, [stagedCourses]);
  const courseQualityMap = useMemo(() => Object.fromEntries(
    stagedCourses.filter(course => course.courseQuality)
      .map(course => [course.id, course.courseQuality!]),
  ) as Record<number, CourseQualityData>, [stagedCourses]);
  const [qualityRefreshState, setQualityRefreshState] = useState<Record<number, "refreshing" | "unavailable">>({});
  const qualityRefreshVersion = useRef<Record<number, number>>({});
  const beginQualityRefresh = (id: number) => {
    const version = (qualityRefreshVersion.current[id] ?? 0) + 1;
    qualityRefreshVersion.current[id] = version;
    setQualityRefreshState(prev => ({ ...prev, [id]: "refreshing" }));
    return version;
  };
  const [qualityExpanded, setQualityExpanded] = useState<Set<number>>(new Set());
  const [qualitySortDesc, setQualitySortDesc] = useState(false);
  const [lastScrapeInfo, setLastScrapeInfo] = useState<{ jobId: string; startedAt: string | null; completedAt: string | null; durationMs: number | null; totalFound: number; staged: number; skipped: number; errors: number; coverageReport?: RunCoverageReport | null } | null>(null);
  const [runCoverageReport, setRunCoverageReport] = useState<RunCoverageReport | null>(
    initialReviewState?.coverageReport ?? null,
  );
  const [reviewRunBreakdown, setReviewRunBreakdown] = useState<ReviewRunBreakdownItem[]>(
    initialReviewState?.runBreakdown ?? [],
  );
  const [reviewReloadedAt, setReviewReloadedAt] = useState<number | null>(null);
  const [showReview, setShowReview] = useState(Boolean(initialReviewState));
  const [reviewJobId, setReviewJobId] = useState<string | null>(
    initialReviewState?.jobId ?? null,
  );
  const [reviewRefreshing, setReviewRefreshing] = useState(false);
  const [latestAvailableJobId, setLatestAvailableJobId] = useState<string | null>(null);
  const latestAvailableJobIdRef = useRef<string | null>(null);
  // Refs so callbacks can read current review state without stale closure issues
  const showReviewRef = useRef(false);
  const reviewJobIdRef = useRef<string | null>(null);
  const [editingCourse, setEditingCourse] = useState<StagedCourse | null>(null);
  const { user: reviewer } = useAuth();
  useEffect(() => { pruneExpiredCourseDrafts(); }, []);
  const [loadedEditCourse, setLoadedEditCourse] = useState<StagedCourse | null>(null);
  const [recoverableDraft, setRecoverableDraft] = useState<CourseDraft | null>(null);
  const [confirmDiscardEdit, setConfirmDiscardEdit] = useState(false);
  const [editSaveError, setEditSaveError] = useState<{ title: string; message: string } | null>(null);
  const [editSaving, setEditSaving] = useState(false);
  const editSession = useRef<{ courseId: number; draftKey: string | null; reviewerId: number | null } | null>(null);
  const hasDirtyEdit = !!(editingCourse && loadedEditCourse
    && hasUnsavedCourseEdits(editingCourse, loadedEditCourse));
  useEffect(() => {
    const session = editSession.current;
    if (!session?.draftKey || !editingCourse || !loadedEditCourse
      || session.courseId !== editingCourse.id || session.reviewerId !== reviewer?.id) return;
    // Opening the editor must not erase the offered draft before the reviewer decides.
    if (recoverableDraft && !hasDirtyEdit) return;
    try {
      if (!hasDirtyEdit) {
        localStorage.removeItem(session.draftKey);
      } else {
        const changes = Object.fromEntries(EDITABLE_COURSE_FIELDS
          .filter(field => JSON.stringify(editingCourse[field] ?? null) !== JSON.stringify(loadedEditCourse[field] ?? null))
          .map(field => [field, editingCourse[field]])) as Partial<StagedCourse>;
        localStorage.setItem(session.draftKey, JSON.stringify({
          savedAt: Date.now(), baseline: editableSnapshot(loadedEditCourse), changes,
        } satisfies CourseDraft));
      }
    } catch { /* Browser storage may be disabled; editing and saving still work. */ }
  }, [editingCourse, loadedEditCourse, hasDirtyEdit, recoverableDraft, reviewer?.id]);
  const dirtyEditRef = useRef(hasDirtyEdit);
  dirtyEditRef.current = hasDirtyEdit;
  useEffect(() => registerCourseEditNavigationGuard(() => dirtyEditRef.current, () => {
    if (editSession.current?.draftKey) {
      try { localStorage.removeItem(editSession.current.draftKey); } catch { /* storage unavailable */ }
    }
  }), []);
  useEffect(() => {
    const editPageUrl = window.location.href;
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      if (!dirtyEditRef.current && !hasUnsavedCourseReports()) return;
      event.preventDefault();
      event.returnValue = "";
    };
    const onPopState = (event: PopStateEvent) => {
      if (window.location.href === editPageUrl || confirmCourseEditNavigation()) return;
      // popstate fires after the URL changes. Restore it before Wouter sees the
      // event, so cancelling Back keeps both the draft and the review page.
      event.stopImmediatePropagation();
      window.history.pushState(null, "", editPageUrl);
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    window.addEventListener("popstate", onPopState, true);
    return () => {
      window.removeEventListener("beforeunload", onBeforeUnload);
      window.removeEventListener("popstate", onPopState, true);
    };
  }, []);
  const closeEditCourse = () => {
    if (editSession.current?.draftKey) {
      try { localStorage.removeItem(editSession.current.draftKey); } catch { /* storage unavailable */ }
    }
    dirtyEditRef.current = false;
    editSession.current = null;
    setEditingCourse(null);
    setLoadedEditCourse(null);
    setRecoverableDraft(null);
    setConfirmDiscardEdit(false);
    setEditSaveError(null);
    setEditSaving(false);
  };
  const requestCloseEditCourse = () => {
    if (confirmDiscardEdit) return;
    if (editingCourse && loadedEditCourse && hasUnsavedCourseEdits(editingCourse, loadedEditCourse)) {
      setConfirmDiscardEdit(true);
    } else {
      closeEditCourse();
    }
  };
  const [editLoadingId, setEditLoadingId] = useState<number | null>(null);
  const editRequest = useRef<AbortController | null>(null);
  useEffect(() => () => editRequest.current?.abort(), []);
  const [reviewDetail, setReviewDetail] = useState<CourseReviewPayload | null>(null);
  const [rejectingIds, setRejectingIds] = useState<number[] | null>(null);
  const [rejectReason, setRejectReason] = useState("");
  const [rejectFieldKey, setRejectFieldKey] = useState("general");
  const [rejectSubmitting, setRejectSubmitting] = useState(false);
  const [approving, setApproving] = useState(false);
  const [accuracyGate, setAccuracyGate] = useState<AccuracyGateReport | null>(null);
  const approvalInFlight = useRef(false);
  const [approveProgress, setApproveProgress] = useState<{ done: number; total: number } | null>(null);
  const [approvalFailures, setApprovalFailures] = useState<ApprovalFailure[]>([]);
  const approvalFailureGeneration = useRef(0);
  useEffect(() => {
    // Discard, rather than merely hide, evidence-bound transient messages.
    // Restoring an old value later must never resurrect a cleared attempt.
    const remaining = approvalFailures.filter(failure => stagedCourses.some(course =>
      course.id === failure.id && failure.evidenceKey === approvalEvidenceKey(course)));
    if (remaining.length !== approvalFailures.length) setApprovalFailures(remaining);
  }, [stagedCourses, approvalFailures]);
  const [approvingId, setApprovingId] = useState<number | null>(null);
  const [selectedIds, setSelectedIds] = useState<Set<number>>(
    () => new Set(groupLegacyCampusRows(initialReviewState?.courses ?? [])
      .filter(group => group.ids.length === 1).map(group => group.course.id)),
  );
  const [removalReconciliation, setRemovalReconciliation] = useState<RemovalReconciliation | null>(null);
  const [removalDecisionId, setRemovalDecisionId] = useState<number | null>(null);
  const [scrapeUniName, setScrapeUniName] = useState("");
  const [scrapeTargetUrl, setScrapeTargetUrl] = useState("");
  const [stopping, setStopping] = useState(false);
  const [showForceCancelDialog, setShowForceCancelDialog] = useState(false);
  const [forceResetKey, setForceResetKey] = useState(0);
  const [awaitingApproval, setAwaitingApproval] = useState<ApprovalSummary | null>(null);
  const [approvalLoading, setApprovalLoading] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [feePageUrl, setFeePageUrl] = useState("");
  const [requirementsPageUrl, setRequirementsPageUrl] = useState("");
  const [scholarshipPageUrl, setScholarshipPageUrl] = useState("");
  const [academicRequirementsPageUrl, setAcademicRequirementsPageUrl] = useState("");
  const [defaultStudyMode, setDefaultStudyMode] = useState("");
  const [fastMode, setFastMode] = useState(false);

  // ── Country auto-detection from URL TLD ──────────────────────────────────
  // When the user is creating a new university and the country field is blank,
  // auto-fill it based on the TLD/ccTLD of the first scrape URL.  The user
  // can always override it manually.  We only fire when the first URL changes
  // AND no university is selected (i.e. "Create New" mode is active).
  useEffect(() => {
    if (selectedUni && selectedUni !== ALL) return; // existing uni selected — don't touch
    if (newUniCountry.trim()) return;               // user already filled in a country
    const firstUrl = scrapeUrls[0]?.trim() ?? "";
    if (!firstUrl) return;
    const detected = detectCountryFromUrl(firstUrl);
    if (detected) setNewUniCountry(detected);
  }, [scrapeUrls, selectedUni, newUniCountry]);

  // ── Scrape History (persistent, browseable after a run completes) ────────
  type HistoryRun = {
    runtimeJobId: string;
    universityId: number | null;
    universityName: string | null;
    url: string | null;
    status: string;
    totalFound: number | null;
    imported: number | null;
    skipped: number | null;
    errors: number | null;
    startedAt: string | null;
    completedAt: string | null;
    errorMessage: string | null;
    releaseRevision: string | null;
    releaseHistory: Array<{
      claim: number;
      release: string;
      claimedAt: string;
    }>;
    releaseWarnings: Array<{
      ruleId: string;
      severity: "warning";
      message: string;
      jobHref: string;
    }>;
    durationMs: number | null;
    stagedCount: number;
    jobType?: string;
    updatedExistingCount?: number | null;
    approvedCount: number;
    rejectedCount: number;
    requeueCount: number;
    snapshotCount: number;
    latestSnapshotAt: string | null;
    htmlCompaction: {
      attempts: number;
      accepted: number;
      fail_open: number;
      elapsed_ms: number;
      reduction_rate: number;
      acceptance_rate: number;
      fail_open_reasons: Record<string, number>;
    } | null;
    htmlCompactionAlerts: Array<{
      ruleId: string;
      severity: string;
      message: string;
    }>;
    antiBotChallenges: {
      rejections: Record<string, number>;
      unresolved: Record<string, number>;
      rejection_total: number;
      unresolved_total: number;
    } | null;
    catalogueGuard: {
      kind: "discovery_filter_collapse" | "catalogue_below_expected_min";
      status: "failed_degraded" | "completed_with_warnings";
      level: "error" | "warning";
      message: string;
      raw_discovered: number;
      extractable: number;
      staged: number;
      expected_min_courses: number;
    } | null;
    listingPageSummary?: {
      coverage: "complete" | "incomplete";
      configured: number;
      succeeded: number;
      failed: number;
      not_attempted: number;
      retried: number;
      expected_min_courses?: number | null;
      pages: Array<{
        url: string;
        status: "succeeded" | "failed" | "not_attempted";
        attempts: number;
        links_added: number;
      }>;
      omitted: number;
    } | null;
    targetedRetryDiagnostic: TargetedRetryDiagnostic | null;
  };
  type HistoryLogEntry = { sequence: number; event: string; createdAt: string; message?: string; phase?: string; [k: string]: unknown };
  // History also requests summary rows; the Sources panel hydrates evidence
  // only when expanded. Older full history responses remain supported.
  type HistoryStagedCourse = ReviewStagedCourse & {
    scrapeJobId: string;
    universityId: number;
  };
  type UnresolvedCourseUrl = {
    url: string;
    courseName: string | null;
    reason: string;
    detail: string | null;
    sourceError: string | null;
    retryError: string | null;
    createdAt: string | null;
  };
  type HistoryDetail = {
    logs: HistoryLogEntry[];
    stagedCourses: HistoryStagedCourse[];
    unresolvedCourses: UnresolvedCourseUrl[];
  };
  type RecoverySummary = {
    coursesWithRecovery: number;
    pending: number;
    applied: number;
    rejected: number;
    highConfidencePending: number;
  };

  // ── Compare / Restore types ───────────────────────────────────────────────
  type CompareJobMeta = {
    runtimeJobId: string;
    universityName: string | null;
    universityId: number | null;
    status: string;
    startedAt: string | null;
    completedAt: string | null;
    totalFound: number;
    staged: number;
    approved: number;
  };
  type DiffEntry = { a: unknown; b: unknown };
  type MatchedCourse = {
    course_name: string;
    has_diff: boolean;
    diffs: Record<string, DiffEntry>;
  };
  type CompareResult = {
    run_a: CompareJobMeta;
    run_b: CompareJobMeta;
    same_university: boolean;
    matched: MatchedCourse[];
    only_in_a: string[];
    only_in_b: string[];
    changed_count: number;
    unchanged_count: number;
  };

  const [historyRuns, setHistoryRuns] = useState<HistoryRun[]>([]);
  const [historyCourseReportOpenRequests, setHistoryCourseReportOpenRequests] = useState<Record<string, number>>({});
  const [historyTotal, setHistoryTotal] = useState(0);
  const [historyPage, setHistoryPage] = useState(1);
  const [historyPageSize, setHistoryPageSize] = useState<10 | 50 | 100>(10);
  const [historyUniversityId, setHistoryUniversityId] = useState("all");
  const [historyReleaseRevision, setHistoryReleaseRevision] = useState("");
  const [historyMixedReleaseOnly, setHistoryMixedReleaseOnly] = useState(false);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [expandedHistoryId, setExpandedHistoryId] = useState<string | null>(null);
  const [openHistoryAssistantJobId, setOpenHistoryAssistantJobId] = useState<string | null>(() => {
    try {
      return window.localStorage.getItem("scrape-history-assistant-job:v1") || null;
    } catch {
      return null;
    }
  });
  const toggleHistoryAssistant = (jobId: string) => {
    setOpenHistoryAssistantJobId((prev) => {
      const next = prev === jobId ? null : jobId;
      try {
        if (next) window.localStorage.setItem("scrape-history-assistant-job:v1", next);
        else window.localStorage.removeItem("scrape-history-assistant-job:v1");
      } catch {
        // ignore storage failures
      }
      return next;
    });
  };
  const [historyDetailLoading, setHistoryDetailLoading] = useState(false);
  const [historyDetail, setHistoryDetail] = useState<HistoryDetail | null>(null);
  const [historyView, setHistoryView] = useState<"logs" | "courses">("logs");
  const [historyLogFilter, setHistoryLogFilter] = useState("");
  const [recoverySummaries, setRecoverySummaries] = useState<Record<string, RecoverySummary>>({});
  const [selectedUnresolvedUrls, setSelectedUnresolvedUrls] = useState<Record<string, Set<string>>>({});
  const [retryingUnresolvedJob, setRetryingUnresolvedJob] = useState<string | null>(null);
  const [restoringReviewJob, setRestoringReviewJob] = useState<string | null>(null);
  // Compare / Restore state
  const [historySelected, setHistorySelected] = useState<Set<string>>(new Set());
  const [comparing, setComparing] = useState(false);
  const [compareResult, setCompareResult] = useState<CompareResult | null>(null);
  const [restoring, setRestoring] = useState<string | null>(null);

  // Raw snapshot source dialog state
  type SnapItem = {
    id: number;
    snapshot_type: string;
    fetch_method: string | null;
    content_length: number | null;
    fetched_at: string | null;
    scraper_commit: string | null;
    yaml_version: string | null;
    original_extraction: Record<string, unknown>;
    download_url: string | null;
    has_text: boolean;
  };
  const [sourceDialogCourse, setSourceDialogCourse] = useState<StagedCourse | null>(null);
  const [courseSnaps, setCourseSnaps] = useState<SnapItem[]>([]);
  const [courseSnapsLoading, setCourseSnapsLoading] = useState(false);
  const [courseSnapsError, setCourseSnapsError] = useState<string | null>(null);
  const [promptTexts, setPromptTexts] = useState<Record<number, string | null>>({});
  const [promptTextsLoading, setPromptTextsLoading] = useState<Record<number, boolean>>({});

  // Replay dialog state
  type ReplayDiff = {
    url: string;
    new_name: string;
    snapshot_type: string;
    fetch_method: string | null;
    fetched_at: string | null;
    scraper_commit: string | null;
    changes: Record<string, { old: unknown; new: unknown }>;
  };
  type ReplayResult = {
    job_id: string;
    replayed: number;
    changed: number;
    unchanged: number;
    errors: number;
    commit: boolean;
    message: string;
    diffs: ReplayDiff[];
  };
  const [replayDialogOpen, setReplayDialogOpen] = useState(false);
  const [replayTargetJobId, setReplayTargetJobId] = useState<string | null>(null);
  const [replayCourseUrl, setReplayCourseUrl] = useState<string | null>(null);
  const [replayResult, setReplayResult] = useState<ReplayResult | null>(null);
  const [replayLoading, setReplayLoading] = useState(false);
  const [replayError, setReplayError] = useState<string | null>(null);
  const [replayCommitting, setReplayCommitting] = useState(false);
  const [replayLogs, setReplayLogs] = useState<Array<{ event: string; message: string; current?: number; total?: number }>>([]);
  const [replayElapsed, setReplayElapsed] = useState(0);
  const replayLogEndRef = useRef<HTMLDivElement>(null);

  // Source-dialog inline replay state (resets when dialog closes)
  const [sdReplayLoading, setSdReplayLoading] = useState(false);
  const [sdReplayResult, setSdReplayResult] = useState<ReplayResult | null>(null);
  const [sdReplayError, setSdReplayError] = useState<string | null>(null);
  const [sdReplayCommitting, setSdReplayCommitting] = useState(false);

  const fetchHistory = useCallback(async () => {
    setLoadingHistory(true);
    try {
      const offset = (historyPage - 1) * historyPageSize;
      const params = new URLSearchParams({
        limit: String(historyPageSize),
        offset: String(offset),
      });
      if (historyUniversityId !== "all") {
        params.set("university_id", historyUniversityId);
      }
      const releaseRevision = historyReleaseRevision.trim();
      if (releaseRevision) {
        params.set("release_revision", releaseRevision);
      }
      if (historyMixedReleaseOnly) {
        params.set("mixed_release", "true");
      }
      const res = await fetch(`/api/scrape/history?${params.toString()}`);
      const data = await readResponseJson<{ runs: HistoryRun[]; total?: number }>(res);
      setHistoryRuns(data?.runs ?? []);
      setHistoryTotal(data?.total ?? (data?.runs?.length ?? 0));
    } catch {
      // Non-fatal — empty state will render.
    } finally {
      setLoadingHistory(false);
    }
  }, [
    historyMixedReleaseOnly,
    historyPage,
    historyPageSize,
    historyReleaseRevision,
    historyUniversityId,
  ]);

  const openHistoryDetail = useCallback(async (runtimeJobId: string, view: "logs" | "courses") => {
    if (expandedHistoryId === runtimeJobId && historyView === view) {
      setExpandedHistoryId(null);
      return;
    }
    setExpandedHistoryId(runtimeJobId);
    setHistoryView(view);
    setHistoryLogFilter("");
    setHistoryDetailLoading(true);
    setHistoryDetail(null);
    try {
      const [detailRes, summaryRes] = await Promise.all([
        fetch(`/api/scrape/history/${encodeURIComponent(runtimeJobId)}?view=summary`),
        fetch(`/api/scrape/recovery/summary/${runtimeJobId}`),
      ]);
      const data = await readResponseJson<HistoryDetail>(detailRes);
      const unresolvedCourses = data?.unresolvedCourses ?? [];
      setHistoryDetail({
        logs: data?.logs ?? [],
        stagedCourses: data?.stagedCourses ?? [],
        unresolvedCourses,
      });
      setSelectedUnresolvedUrls((prev) => ({
        ...prev,
        [runtimeJobId]: new Set(unresolvedCourses.map((course) => course.url)),
      }));
      try {
        const summary = await readResponseJson<RecoverySummary>(summaryRes);
        if (summary) {
          setRecoverySummaries(prev => ({ ...prev, [runtimeJobId]: summary }));
        }
      } catch {
        // non-fatal — recovery summary is an enhancement
      }
    } catch {
      setHistoryDetail({ logs: [], stagedCourses: [], unresolvedCourses: [] });
    } finally {
      setHistoryDetailLoading(false);
    }
  }, [expandedHistoryId, historyView]);

  const toggleUnresolvedUrl = useCallback((jobId: string, url: string) => {
    setSelectedUnresolvedUrls((prev) => {
      const next = new Set(prev[jobId] ?? []);
      if (next.has(url)) next.delete(url); else next.add(url);
      return { ...prev, [jobId]: next };
    });
  }, []);

  const retrySelectedUnresolvedUrls = useCallback(async (jobId: string) => {
    const urls = [...(selectedUnresolvedUrls[jobId] ?? [])];
    if (urls.length === 0) {
      toast({ title: "Select at least one unresolved URL", variant: "destructive" });
      return;
    }
    setRetryingUnresolvedJob(jobId);
    try {
      const res = await fetch(`/api/scrape/history/${jobId}/retry-unresolved`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ urls }),
      });
      if (!res.ok) {
        toast({
          title: "Could not queue retry",
          description: await getFetchErrorMessage(res),
          variant: "destructive",
        });
        return;
      }
      const data = await readResponseJson<{ jobId: string }>(res);
      toast({
        title: `Retry queued for ${urls.length} URL${urls.length === 1 ? "" : "s"}`,
        description: data?.jobId ? `Focused job: ${data.jobId}` : "Only the selected course pages will be retried.",
      });
      await fetchHistory();
    } catch {
      toast({ title: "Could not queue retry", description: "Network error", variant: "destructive" });
    } finally {
      setRetryingUnresolvedJob(null);
    }
  }, [fetchHistory, selectedUnresolvedUrls, toast]);

  type RestoreReviewResult = {
    restored: number;
    candidates: number;
    skipped_existing: number;
    legacy_candidates: number;
    full_fidelity: boolean;
    message: string;
  };

  const restoreMissingReviewRows = useCallback(async (jobId: string) => {
    setRestoringReviewJob(jobId);
    try {
      const previewRes = await fetch(`/api/scrape/restore-review/${jobId}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ commit: false }),
      });
      if (!previewRes.ok) {
        toast({
          title: "Could not check review backups",
          description: await getFetchErrorMessage(previewRes),
          variant: "destructive",
        });
        return;
      }
      const preview = await readResponseJson<RestoreReviewResult>(previewRes);
      if (!preview || preview.restored === 0) {
        toast({
          title: "No missing review rows",
          description: preview?.candidates
            ? "Every backed-up course already has a review or published row."
            : "This scrape chain has no usable staged-row backups.",
        });
        return;
      }

      const fidelityNote = preview.full_fidelity
        ? "All candidates have exact post-staging backups."
        : `${preview.legacy_candidates} candidate(s) only have older extraction snapshots and may contain fewer review fields.`;
      if (!window.confirm(
        `Restore ${preview.restored} missing pending review row${preview.restored === 1 ? "" : "s"}?\n\n${fidelityNote}\n\nExisting approved, published, and pending courses will not be duplicated.`,
      )) return;

      const commitRes = await fetch(`/api/scrape/restore-review/${jobId}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ commit: true }),
      });
      if (!commitRes.ok) {
        toast({
          title: "Review restore failed",
          description: await getFetchErrorMessage(commitRes),
          variant: "destructive",
        });
        return;
      }
      const result = await readResponseJson<RestoreReviewResult>(commitRes);
      toast({
        title: `Restored ${result?.restored ?? 0} review row${result?.restored === 1 ? "" : "s"}`,
        description: result?.full_fidelity
          ? "Original staged values and source-job links were restored."
          : result?.message,
      });
      await fetchHistory();
    } catch {
      toast({
        title: "Review restore failed",
        description: "Network error",
        variant: "destructive",
      });
    } finally {
      setRestoringReviewJob(null);
    }
  }, [fetchHistory, toast]);

  useEffect(() => {
    void fetchHistory();
  }, [fetchHistory]);

  const toggleHistorySelect = useCallback((jobId: string) => {
    setHistorySelected(prev => {
      const next = new Set(prev);
      if (next.has(jobId)) {
        next.delete(jobId);
      } else if (next.size < 2) {
        next.add(jobId);
      }
      return next;
    });
    setCompareResult(null);
  }, []);

  const runCompare = useCallback(async () => {
    const [jobA, jobB] = [...historySelected];
    if (!jobA || !jobB) return;
    setComparing(true);
    setCompareResult(null);
    try {
      const res = await fetch(`/api/scrape/history/compare?job_a=${jobA}&job_b=${jobB}`);
      const data = await readResponseJson<CompareResult>(res);
      if (data) setCompareResult(data);
    } catch {
      // Non-fatal — empty state will render
    } finally {
      setComparing(false);
    }
  }, [historySelected]);

  const restoreVersion = useCallback(async (jobId: string) => {
    setRestoring(jobId);
    try {
      const res = await fetch(`/api/scrape/history/${jobId}/restore`, { method: "POST" });
      const data = await readResponseJson<{ restored: number; skipped: number; errors: number; university_name?: string }>(res);
      if (data) {
        toast({
          title: `Restored ${data.restored} course${data.restored === 1 ? "" : "s"}`,
          description: `From: ${data.university_name ?? "this run"}${data.errors > 0 ? ` · ${data.errors} error(s)` : ""}`,
        });
      }
    } catch {
      toast({ title: "Restore failed", variant: "destructive" });
    } finally {
      setRestoring(null);
    }
  }, [toast]);

  const formatHistoryDuration = (ms: number | null): string => {
    if (!ms || ms < 0) return "—";
    const totalSec = Math.floor(ms / 1000);
    const m = Math.floor(totalSec / 60);
    const s = totalSec % 60;
    if (m === 0) return `${s}s`;
    return `${m}m ${s}s`;
  };

  const formatHistoryDate = (iso: string | null): string => {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "—";
    return d.toLocaleString(undefined, { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  };

  const historyStatusBadge = (status: string, errors: number | null) => {
    status = visibleScrapeStatus(status, errors);
    const map: Record<string, { label: string; cls: string }> = {
      completed: { label: "Completed", cls: "bg-green-100 text-green-700" },
      completed_with_errors: {
        label: `Completed · ${errors ?? 0} error${errors === 1 ? "" : "s"}`,
        cls: "bg-amber-100 text-amber-800",
      },
      failed: { label: "✗", cls: "bg-red-100 text-red-700" },
      stopped: { label: "■", cls: "bg-gray-200 text-gray-700" },
      running: { label: "●", cls: "bg-blue-100 text-blue-700" },
      queued: { label: "…", cls: "bg-gray-100 text-gray-600" },
      awaiting_approval: { label: "?", cls: "bg-yellow-100 text-yellow-700" },
    };
    const s = map[status] ?? { label: status, cls: "bg-gray-100 text-gray-600" };
    return <span className={`inline-block px-1.5 py-0.5 rounded text-xs font-mono ${s.cls}`}>{s.label}</span>;
  };

  const { data: uniData } = useListUniversities({ limit: 250 });
  const selectedUniversityName = useMemo(() => {
    const stagedUniversityId = stagedCourses[0]?.universityId;
    const stagedName = stagedUniversityId
      ? uniData?.data?.find((u) => u.id === stagedUniversityId)?.name ?? ""
      : "";
    if (stagedName) return stagedName;
    if (selectedUni && selectedUni !== ALL) {
      return uniData?.data?.find((u) => String(u.id) === selectedUni)?.name ?? "";
    }
    return scrapeUniName.trim();
  }, [scrapeUniName, selectedUni, stagedCourses, uniData]);

  const fetchJobs = async () => {
    setLoadingJobs(true);
    try {
      const res = await fetch("/api/import/history");
      if (res.ok) {
        const rows = await readResponseJson<ImportJob[]>(res);
        if (rows) setJobs(rows);
      }
    } finally {
      setLoadingJobs(false);
    }
  };

  useEffect(() => { fetchJobs(); }, []);

  const refreshUniversityCoverage = useCallback(async (signal?: AbortSignal) => {
    if (!uniData?.data) return;
    const res = await fetch("/api/courses/counts-by-university", { signal });
    if (!res.ok) throw new Error("University coverage could not be loaded.");
    const data = await readResponseJson<UniversityCourseCounts>(res);
    if (!data?.counts) throw new Error("University coverage response was incomplete.");
    if (!signal?.aborted) setUniStats(uniData.data.map(u => ({
      id: u.id, name: u.name, country: u.country, city: u.city,
      courseCount: data.counts[String(u.id)] ?? 0,
    })));
  }, [uniData?.data]);

  useEffect(() => {
    const controller = new AbortController();
    void refreshUniversityCoverage(controller.signal).catch(error => {
      if (!controller.signal.aborted) toast({ title: "Coverage unavailable", description: String(error), variant: "destructive" });
    });
    return () => controller.abort();
  }, [refreshUniversityCoverage]);

  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [scrapeLogs]);

  useEffect(() => {
    if (replayLogEndRef.current) replayLogEndRef.current.scrollIntoView({ behavior: "smooth" });
  }, [replayLogs]);

  useEffect(() => {
    if (!replayLoading) { setReplayElapsed(0); return; }
    setReplayElapsed(0);
    const t = setInterval(() => setReplayElapsed(s => s + 1), 1000);
    return () => clearInterval(t);
  }, [replayLoading]);

  const toggleQualityExpanded = useCallback((id: number) => {
    setQualityExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id); else next.add(id);
      return next;
    });
  }, []);

  const loadStagedCourses = useCallback(async (jobId: string, allowLatestFallback = true): Promise<boolean> => {
    if (campusLoadBusy.current && campusRequest.current?.jobId === jobId) return false;
    campusRequest.current?.controller.abort();
    const controller = new AbortController();
    campusRequest.current = { jobId, controller };
    const failureGenerationAtStart = approvalFailureGeneration.current;
    campusLoadBusy.current = true;
    setCampusProgress({ done: 0, total: 0 });
    try {
      const res = await fetch(`/api/scrape/staged/${encodeURIComponent(jobId)}?view=summary&scope=university`, {
        signal: controller.signal,
        credentials: "include",
        cache: "no-store",
      });
      if (!res.ok) {
        throw new Error(await getFetchErrorMessage(res));
      }
      const payload = await readResponseJson<unknown>(res);
      if (controller.signal.aborted) return false;
      // An older in-flight read is not authority for a failure that arrived
      // after that read began. Keep both the latest row and its new message.
      if (failureGenerationAtStart !== approvalFailureGeneration.current) return false;
      if (!payload) return false;
        const data: StagedCourse[] = (Array.isArray(payload)
          ? (payload as StagedCourse[])
          : ((payload as { courses?: StagedCourse[] }).courses ?? []))
          .map((course) => normalizeStagedCourse(course));
        const payloadObj = Array.isArray(payload)
          ? null
          : (payload as {
            courses?: StagedCourse[];
            lastScrape?: typeof lastScrapeInfo;
            coverageReport?: RunCoverageReport | null;
            runBreakdown?: ReviewRunBreakdownItem[];
          });
        const lastScrape = payloadObj?.lastScrape ?? null;
        const coverageReport = lastScrape?.coverageReport ?? payloadObj?.coverageReport ?? null;
        setLastScrapeInfo(lastScrape);
        setRunCoverageReport(coverageReport);
        setReviewRunBreakdown(Array.isArray(payloadObj?.runBreakdown) ? payloadObj.runBreakdown : []);
        if (controller.signal.aborted) return false;
        const pending = data.filter((c: StagedCourse) => isPendingReviewStatus(c.status));

        // If this job has been cleared by a newer scrape, auto-load the latest instead.
        const _latestJobId = latestAvailableJobIdRef.current;
        if (allowLatestFallback && pending.length === 0 && _latestJobId && _latestJobId !== jobId) {
          campusLoadBusy.current = false;
          return loadStagedCourses(_latestJobId);
        }

        const switchingJobs = reviewJobIdRef.current !== jobId;
        const previous = stagedCoursesRef.current;
        const groupedIds = new Set(groupLegacyCampusRows(pending)
          .filter(group => group.ids.length > 1).flatMap(group => group.ids));
        setSelectedIds(current => {
          const previousIds = new Set(previous.map(course => course.id));
          const selectAll = switchingJobs || previous.length === 0
            || previous.every(course => current.has(course.id));
          return new Set(pending.filter(course =>
            !groupedIds.has(course.id)
            && (selectAll || current.has(course.id) || !previousIds.has(course.id))
          ).map(course => course.id));
        });
        stagedCoursesRef.current = pending;
        setApprovalFailures([]);
        setStagedCourses(pending);
        setReviewReloadedAt(Date.now());
        reviewJobIdRef.current = jobId;
        setReviewJobId(jobId);
        setShowReview(true);
        if (pending.length > 0) setLatestAvailableJobId(null);
        fetch(`/api/scrape/jobs/${jobId}/removal-reconciliation`, { credentials: "include", cache: "no-store" })
          .then((r) => r.ok ? r.json() : null)
          .then((reconciliation: RemovalReconciliation | null) => setRemovalReconciliation(reconciliation))
          .catch(() => setRemovalReconciliation(null));
        setQualityExpanded(new Set());
      return true;
    } catch (error) {
      console.error(`Failed to load staged courses for ${jobId}`, error);
      return false;
    } finally {
      if (campusRequest.current?.controller === controller) {
        campusLoadBusy.current = false;
        if (!controller.signal.aborted) setCampusProgress(null);
      }
    }
  }, []);

  const handleRefreshReview = useCallback(async () => {
    if (!reviewJobId || reviewRefreshing) return;
    setReviewRefreshing(true);
    try {
      const refreshed = await loadStagedCourses(reviewJobId);
      if (refreshed) {
        toast({
          title: "Review refreshed",
          description: "Staged courses and quality scores were reloaded.",
        });
      } else {
        toast({
          title: "Refresh failed",
          description: "The latest staged courses could not be loaded.",
          variant: "destructive",
        });
      }
    } finally {
      setReviewRefreshing(false);
    }
  }, [loadStagedCourses, reviewJobId, reviewRefreshing, toast]);

  const refreshRemovalReconciliation = useCallback(async () => {
    if (!reviewJobId) return;
    const res = await fetch(`/api/scrape/jobs/${reviewJobId}/removal-reconciliation`, {
      credentials: "include",
      cache: "no-store",
    });
    if (res.ok) setRemovalReconciliation(await res.json());
  }, [reviewJobId]);

  useEffect(() => {
    if (reviewJobId && stagedCourses.length === 0) void refreshRemovalReconciliation();
  }, [reviewJobId, stagedCourses.length, refreshRemovalReconciliation]);

  const handleRemovalDecision = async (courseId: number, decision: "remove" | "keep") => {
    if (!reviewJobId) return;
    setRemovalDecisionId(courseId);
    try {
      const res = await fetch(`/api/scrape/jobs/${reviewJobId}/removal-reconciliation/${courseId}`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ decision }),
      });
      if (!res.ok) {
        toast({ title: "Could not save removal decision", description: await getFetchErrorMessage(res), variant: "destructive" });
      } else {
        await refreshRemovalReconciliation();
        toast({
          title: decision === "remove" ? "Course marked inactive" : "Course kept active",
          description: "The decision and scrape source were recorded.",
        });
      }
    } finally {
      setRemovalDecisionId(null);
    }
  };

  // Keep refs in sync so auto-complete handler can read current review state.
  useEffect(() => { showReviewRef.current = showReview; }, [showReview]);
  useEffect(() => { reviewJobIdRef.current = reviewJobId; }, [reviewJobId]);
  useEffect(() => { latestAvailableJobIdRef.current = latestAvailableJobId; }, [latestAvailableJobId]);

  const handleReviewReady = useCallback((jobId: string, _uniName?: string, force?: boolean) => {
    // BEHAVIOUR CONTRACT (see shouldLoadForBackgroundJob in scraping-poll-guard.ts):
    // Background polling must NEVER replace an already open review panel for a
    // different job. Only a deliberate user action (force=true) may switch the
    // review table to another job. This prevents silent table switching when
    // another scrape finishes in the background or another browser tab resumes
    // an active job while the operator is reading staged courses here.
    if (!shouldLoadForBackgroundJob(jobId, { showReview: showReviewRef.current, reviewJobId: reviewJobIdRef.current }, force)) {
      console.debug("[SCRAPE_UI] ignored background staged-course load because review panel is open for another job", { backgroundJobId: jobId, openJobId: reviewJobIdRef.current });
      return;
    }
    loadStagedCourses(jobId, !force);
  }, [loadStagedCourses]);

  // Assistant actions write to review data. Never reload over unsaved edits or
  // report drafts: defer until they are saved/discarded, then refresh.
  const [assistantRefreshDeferred, setAssistantRefreshDeferred] = useState(false);
  const hasDirtyEditRef = useRef(hasDirtyEdit);
  hasDirtyEditRef.current = hasDirtyEdit;
  const handleAssistantReviewChanged = useCallback(() => {
    const jobId = reviewJobIdRef.current;
    if (!jobId) return;
    if (hasDirtyEditRef.current || hasUnsavedCourseReports()) {
      setAssistantRefreshDeferred(true);
      return;
    }
    void loadStagedCourses(jobId);
  }, [loadStagedCourses]);
  // Bumped when a report draft opens/changes/closes so the deferred refresh re-evaluates.
  const [reportGuardTick, setReportGuardTick] = useState(0);
  useEffect(() => {
    if (!assistantRefreshDeferred) return;
    return subscribeCourseReportGuardChanges(() => setReportGuardTick(tick => tick + 1));
  }, [assistantRefreshDeferred, reviewJobId]);
  useEffect(() => {
    if (!assistantRefreshDeferred || hasDirtyEdit || hasUnsavedCourseReports()) return;
    setAssistantRefreshDeferred(false);
    const jobId = reviewJobIdRef.current;
    if (jobId) void loadStagedCourses(jobId);
  }, [assistantRefreshDeferred, hasDirtyEdit, reportGuardTick, loadStagedCourses]);
  useEffect(() => { setAssistantRefreshDeferred(false); }, [reviewJobId]);
  const handleAssistantOpenReview = useCallback((jobId: string) => {
    // Explicit user action; confirm before dropping unsaved edits/report drafts.
    if (!confirmCourseEditNavigation()) return;
    handleReviewReady(jobId, undefined, true);
  }, [handleReviewReady]);

  const resetActiveScrapeState = useCallback((message?: string) => {
    if (pollRef.current) {
      clearTimeout(pollRef.current);
      pollRef.current = null;
    }
    if (pollRequestTimeoutRef.current !== null) {
      window.clearTimeout(pollRequestTimeoutRef.current);
      pollRequestTimeoutRef.current = null;
    }
    pollFailureCountRef.current = 0;
    pollLastSuccessAtRef.current = Date.now();
    setScraping(false);
    setStopping(false);
    setAwaitingApproval(null);
    setActiveJobId(null);
    setUrlQueueProgress(null);
    sessionStorage.removeItem("activeScrapeJob");
    if (message) {
      setScrapeLogs((prev) => [...prev, { event: "error", message }].slice(-MAX_SCRAPE_LOG_LINES));
    }
  }, []);

  const startSingleJob = useCallback(async (url: string): Promise<string | false> => {
    const body: Record<string, unknown> = { url, ...uniBodyRef.current };
    const resp = await fetch("/api/scrape/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!resp.ok) {
      const msg = await getFetchErrorMessage(resp);
      setScrapeLogs((prev) => [...prev, { event: "error", message: msg }].slice(-MAX_SCRAPE_LOG_LINES));
      return false;
    }
    const data = await readResponseJson<{ jobId: string }>(resp);
    if (!data?.jobId) {
      setScrapeLogs((prev) => [...prev, { event: "error", message: "Invalid response from server" }].slice(-MAX_SCRAPE_LOG_LINES));
      return false;
    }
    setActiveJobId(data.jobId);
    setScrapeTargetUrl(url);
    sessionStorage.setItem("activeScrapeJob", data.jobId);
    setScrapeLogs((prev) => [...prev, { event: "status", message: `Scraping ${url}...` }].slice(-MAX_SCRAPE_LOG_LINES));
    return data.jobId;
  }, []);

  const pollJobStatus = useCallback((jobId: string) => {
    if (pollRef.current) clearTimeout(pollRef.current);
    if (pollRequestTimeoutRef.current !== null) {
      window.clearTimeout(pollRequestTimeoutRef.current);
      pollRequestTimeoutRef.current = null;
    }
    logIndexRef.current = 0;
    pollFailureCountRef.current = 0;
    pollInFlightRef.current = false;
    pollWarningShownRef.current = false;
    pollLastSuccessAtRef.current = Date.now();

    const scheduleNextPoll = (delayMs: number) => {
      if (pollRef.current) clearTimeout(pollRef.current);
      pollRef.current = window.setTimeout(() => {
        void poll();
      }, delayMs);
    };

    const maybeReportPollingDelay = () => {
      const idleMs = Date.now() - pollLastSuccessAtRef.current;
      if (
        pollFailureCountRef.current >= SCRAPE_POLL_WARNING_AFTER_FAILURES &&
        idleMs >= SCRAPE_POLL_WARNING_AFTER_IDLE_MS &&
        !pollWarningShownRef.current
      ) {
        pollWarningShownRef.current = true;
        setScrapeLogs((prev) => [...prev, {
          event: "status",
          message: "Local scrape is still running. Status refresh is delayed, but it will keep retrying automatically.",
        }].slice(-MAX_SCRAPE_LOG_LINES));
      }
    };

    const poll = async () => {
      if (pollInFlightRef.current) return;
      pollInFlightRef.current = true;
      let continuePolling = true;
      let nextDelayMs = SCRAPE_POLL_BASE_DELAY_MS;
      try {
        const controller = new AbortController();
        pollRequestTimeoutRef.current = window.setTimeout(() => controller.abort(), SCRAPE_POLL_TIMEOUT_MS);
        const res = await fetch(`/api/scrape/status/${jobId}?since=${logIndexRef.current}`, {
          signal: controller.signal,
          cache: "no-store",
          headers: { "Cache-Control": "no-cache" },
        });
        if (pollRequestTimeoutRef.current !== null) {
          window.clearTimeout(pollRequestTimeoutRef.current);
          pollRequestTimeoutRef.current = null;
        }
        if (res.status === 304) {
          pollFailureCountRef.current = 0;
          pollWarningShownRef.current = false;
          pollLastSuccessAtRef.current = Date.now();
          return;
        }
        if (!res.ok) {
          if (res.status === 404) {
            resetActiveScrapeState("The previous scrape job is no longer available locally.");
            continuePolling = false;
            return;
          }
          pollFailureCountRef.current += 1;
          nextDelayMs = Math.min(SCRAPE_POLL_BASE_DELAY_MS * (pollFailureCountRef.current + 1), SCRAPE_POLL_MAX_DELAY_MS);
          maybeReportPollingDelay();
          return;
        }
        pollFailureCountRef.current = 0;
        pollWarningShownRef.current = false;
        pollLastSuccessAtRef.current = Date.now();
        const data = await readResponseJson<ScrapeStatusResponse>(res);
        if (!data) return;

        if (data.universityName) setScrapeUniName(data.universityName);
        if (data.url) setScrapeTargetUrl(data.url);

        let nextAwaitingApproval: ApprovalSummary | null = null;
        const logs = data.logs;
        let doneLog: ScrapeLog | undefined;
        if (logs && logs.length > 0) {
          setScrapeLogs((prev) => [...prev, ...logs].slice(-MAX_SCRAPE_LOG_LINES));
          if (data.logIndex !== undefined) logIndexRef.current = data.logIndex;

          doneLog = logs.find((l: ScrapeLog) => l.event === "done");
          if (doneLog) setScrapeResult(doneLog);

          const approvalLog = logs.find((l: ScrapeLog) => l.event === "approval_required");
          if (approvalLog) {
            nextAwaitingApproval = {
              totalCourses: approvalLog.totalCourses ?? 0,
              validSamples: approvalLog.validSamples ?? 0,
              rejectedSamples: approvalLog.rejectedSamples ?? 0,
              sampleTotal: approvalLog.sampleTotal ?? 0,
              validExamples: approvalLog.validExamples ?? [],
              rejectedExamples: approvalLog.rejectedExamples ?? [],
              estimatedMinutes: approvalLog.estimatedMinutes ?? 1,
            };
          }
        }

        if (!doneLog && data.status && REVIEWABLE_TERMINAL_STATUSES.has(data.status)) {
          // The job row is authoritative. A polling reconnect can begin after
          // the transient DONE event, so never leave a completed scrape without
          // its result summary merely because that one log row was not received.
          setScrapeResult(resultFromCompletedStatus(data));
        }

        const fetchAlreadyStarted =
          ((data as Record<string, unknown>).current as number ?? 0) > 0 ||
          !!logs?.some((log) =>
            log.event === "progress" ||
            (log.event === "status" && (
              String(log.message || "").includes("User confirmed") ||
              String(log.message || "").includes("Fetching") && log.phase === "extract"
            ))
          );

        if (data.status === "awaiting_approval" && !fetchAlreadyStarted) {
          setAwaitingApproval(nextAwaitingApproval ?? (data.awaitingApproval as ApprovalSummary | null) ?? null);
        } else {
          setAwaitingApproval(null);
        }

        if (data.status !== "queued" && data.status !== "running" && data.status !== "awaiting_approval") {
          setStopping(false);
          setAwaitingApproval(null);
          if (pollRef.current) { clearTimeout(pollRef.current); pollRef.current = null; }
          if (data.status && REVIEWABLE_TERMINAL_STATUSES.has(data.status) && (data.imported ?? 0) > 0) {
            // BEHAVIOUR CONTRACT (mirrors handleReviewReady above):
            // Background polling must NEVER replace an already open review
            // panel for a different job. Only a deliberate user action with
            // force=true may switch the review table. This call site is a
            // background poll completion event (no user gesture), so force
            // is intentionally omitted — the guard will block the switch if
            // the operator has another job's review panel open (including
            // when another browser tab resumed an active job and its poll
            // finished here).
            if (shouldLoadForBackgroundJob(jobId, { showReview: showReviewRef.current, reviewJobId: reviewJobIdRef.current })) {
              loadStagedCourses(jobId);
            } else {
              console.debug("[SCRAPE_UI] ignored background staged-course load because review panel is open for another job", { backgroundJobId: jobId, openJobId: reviewJobIdRef.current });
              setLatestAvailableJobId(jobId);
            }
          }
          // ETA tracking: clear start time when this URL finishes (next URL will reset it).
          if (urlQueueRef.current.length === 0) setScrapeStartTime(null);

          // Process next URL in queue
          const nextUrl = urlQueueRef.current.shift();
          if (nextUrl) {
            continuePolling = false;
            setUrlQueueProgress((prev) => prev ? { ...prev, current: prev.current + 1 } : null);
            setScrapeLogs((prev) => [...prev, { event: "status", message: `── Starting next URL (${nextUrl}) ──` }].slice(-MAX_SCRAPE_LOG_LINES));
            setScrapeStartTime(Date.now());
            const nextJobId = await startSingleJob(nextUrl);
            if (nextJobId) {
              pollJobStatus(nextJobId);
            } else {
              setScraping(false);
              setUrlQueueProgress(null);
            }
          } else {
            setScraping(false);
            setUrlQueueProgress(null);
            continuePolling = false;
          }
        }
      } catch (error) {
        if (pollRequestTimeoutRef.current !== null) {
          window.clearTimeout(pollRequestTimeoutRef.current);
          pollRequestTimeoutRef.current = null;
        }
        pollFailureCountRef.current += 1;
        const aborted =
          (error instanceof DOMException && error.name === "AbortError") ||
          (error instanceof Error && /abort|timeout/i.test(error.message));
        nextDelayMs = Math.min(
          SCRAPE_POLL_BASE_DELAY_MS * (aborted ? pollFailureCountRef.current + 2 : pollFailureCountRef.current + 1),
          SCRAPE_POLL_MAX_DELAY_MS
        );
        maybeReportPollingDelay();
      } finally {
        pollInFlightRef.current = false;
        if (continuePolling) {
          scheduleNextPoll(nextDelayMs);
        }
      }
    };

    void poll();
  }, [loadStagedCourses, resetActiveScrapeState, startSingleJob]);

  useEffect(() => {
    return () => {
      if (pollRef.current) clearTimeout(pollRef.current);
      if (pollRequestTimeoutRef.current !== null) {
        window.clearTimeout(pollRequestTimeoutRef.current);
      }
    };
  }, []);

  // ── Live elapsed-timer tick ─────────────────────────────────────────────
  // Re-render once per second while a scrape is running so the "(Xs elapsed)"
  // label increments smoothly. We gate on `scrapeStartTime` so the timer is
  // off when no scrape is active. setInterval is throttled on background
  // tabs (~1Hz max), but that is fine — we just want monotonic ticks.
  useEffect(() => {
    if (!scrapeStartTime) return;
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, [scrapeStartTime]);

  // ── Snap timer back to truth when the tab regains focus ────────────────
  // Background-tab throttling can leave `now` lagging by tens of seconds.
  // visibilitychange fires the moment the user returns, so we force one
  // refresh — and trigger a status poll if a job is active so the progress
  // numbers (current/total) catch up too.
  useEffect(() => {
    const onVisible = () => {
      if (document.visibilityState !== "visible") return;
      setNow(Date.now());
      if (activeJobId) void pollJobStatus(activeJobId);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [activeJobId, pollJobStatus]);

  useEffect(() => {
    let cancelled = false;
    const savedJobId = sessionStorage.getItem("activeScrapeJob");

    // Helper: recover startedAt from /api/scrape/active for a known job id so
    // the live elapsed-timer can resume after in-tab navigation. Without this,
    // navigating away from /scraping and back leaves scrapeStartTime=null
    // (sessionStorage doesn't persist it), which silently kills the timer.
    const restoreStartTimeFor = (jobId: string) => {
      fetch("/api/scrape/active")
        .then((r) => (r.ok ? r.json() : null))
        .then((data: { activeJobs?: Array<{ id?: string; runtimeJobId?: string; universityName?: string | null; startedAt?: string | null }> } | null) => {
          if (cancelled) return;
          const match = data?.activeJobs?.find((j) => (j.runtimeJobId ?? j.id) === jobId);
          if (!match) return;
          if (match.universityName) setScrapeUniName(match.universityName);
          if (match.startedAt) {
            const t = new Date(match.startedAt).getTime();
            if (!Number.isNaN(t)) setScrapeStartTime(t);
          }
        })
        .catch(() => {});
    };

    if (savedJobId) {
      setActiveJobId(savedJobId);
      setScraping(true);
      setScrapeLogs([]);
      setScrapeResult(null);
      pollJobStatus(savedJobId);
      restoreStartTimeFor(savedJobId);
      return () => { cancelled = true; };
    }
    // Cross-tab sync: no job in sessionStorage, but maybe another browser
    // tab (or the API server itself, after a restart) has a scrape running.
    // Pick it up so every tab on /scraping shows the live progress.
    fetch("/api/scrape/active")
      .then((r) => (r.ok ? r.json() : null))
      .then((data: { activeJobs?: Array<{ id?: string; runtimeJobId?: string; universityName?: string | null; status?: string; startedAt?: string | null }> } | null) => {
        if (cancelled || !data?.activeJobs?.length) return;
        // Backend orders running > awaiting_approval > queued by recency,
        // so [0] is the right job. Accept either `id` or `runtimeJobId`.
        const job = data.activeJobs[0];
        const jobId = job?.runtimeJobId ?? job?.id;
        if (!jobId) return;
        setActiveJobId(jobId);
        if (job.universityName) setScrapeUniName(job.universityName);
        setScraping(true);
        // Restore the elapsed-timer baseline from the server's startedAt so
        // navigating back to /scraping (or opening it in a fresh tab) shows
        // the correct "(Xs elapsed)" instead of starting from 0 or blank.
        if (job.startedAt) {
          const t = new Date(job.startedAt).getTime();
          if (!Number.isNaN(t)) setScrapeStartTime(t);
        }
        setScrapeLogs([{ event: "status", message: `Resumed in-progress scrape (${job.universityName ?? "unknown"}) from another tab/session.` }]);
        setScrapeResult(null);
        sessionStorage.setItem("activeScrapeJob", jobId);
        pollJobStatus(jobId);
      })
      .catch(() => {});
    return () => { cancelled = true; };
  }, [pollJobStatus]);

  const stopScraping = useCallback(async () => {
    if (!activeJobId) return;
    setStopping(true);
    setAwaitingApproval(null);
    try {
      await fetch(`/api/scrape/stop/${activeJobId}`, { method: "POST" });
    } catch {}
    // B15: clear local state immediately. The backend now also flips
    // status='stopped' synchronously (scrape.py:_hard_stop_job), so
    // the next /active poll won't return this job. Don't leave the
    // user staring at "Stopping..." — they pressed Stop, honour it.
    setScraping(false);
    setStopping(false);
    setActiveJobId(null);
    sessionStorage.removeItem("activeScrapeJob");
  }, [activeJobId]);

  // B15: emergency hatch. If the UI ever wedges (dead worker, stale
  // row, broker hiccup) the user can nuke every non-terminal job from
  // the DB so they can start fresh. Backend reaper at /active also
  // self-heals after 90s, but that's too slow when blocked.
  const forceCancelAll = useCallback(() => {
    setShowForceCancelDialog(true);
  }, []);

  const executeForceCancelAll = useCallback(async () => {
    setShowForceCancelDialog(false);
    try {
      const res = await fetch("/api/scrape/force-cancel-all", { method: "POST" });
      if (res.ok) {
        const data = await res.json().catch(() => ({}));
        toast({
          title: "All scrapes cancelled",
          description: `Stopped ${data.cancelled ?? 0} job(s)${data.celery_killed ? `, terminated ${data.celery_killed} worker(s)` : ""}.`,
        });
      } else {
        toast({
          title: "Force cancel failed",
          description: `Server returned ${res.status}. Try refreshing the page.`,
          variant: "destructive",
        });
      }
    } catch (err) {
      toast({
        title: "Force cancel failed",
        description: "Could not reach the server. Try refreshing the page.",
        variant: "destructive",
      });
    }
    // Reset all ScrapeJobCard slots — clear their sessionStorage keys first
    // so resetToIdle() inside each card sees no saved job on its next render.
    for (let i = 0; i < 8; i++) {
      sessionStorage.removeItem(`scrape_slot_${i}_jobId`);
      sessionStorage.removeItem(`scrape_slot_${i}_startTime`);
    }
    setForceResetKey((k) => k + 1);
    // Also reset legacy page-level scrape state
    setScraping(false);
    setStopping(false);
    setActiveJobId(null);
    sessionStorage.removeItem("activeScrapeJob");
    setScrapeLogs([]);
    setAwaitingApproval(null);
  }, [toast]);

  const handleApproval = useCallback(async (proceed: boolean) => {
    if (!activeJobId) return;
    setApprovalLoading(true);
    try {
      const res = await fetch(`/api/scrape/approve/${activeJobId}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ proceed }),
      });
      if (!res.ok) return;
      if (!proceed) {
        setScraping(false);
        setStopping(false);
      }
      setAwaitingApproval(null);
    } catch {}
    setApprovalLoading(false);
  }, [activeJobId]);

  // Auto-proceed: as soon as the backend reports research complete,
  // approve immediately so the bulk fetch starts without manual confirmation.
  // Track per-job so a failed POST never causes an infinite retry loop.
  const autoApprovedRef = useRef<Set<string>>(new Set());
  useEffect(() => {
    if (!awaitingApproval || !activeJobId) return;
    if (autoApprovedRef.current.has(activeJobId)) return;
    autoApprovedRef.current.add(activeJobId);
    handleApproval(true);
  }, [awaitingApproval, activeJobId, handleApproval]);

  const startScraping = useCallback(async () => {
    // Synchronous guard: prevents double-submit in the render window before
    // scraping=true propagates to the DOM and disables the button.
    if (submittingRef.current) return;
    submittingRef.current = true;

    const validUrls = scrapeUrls.map((u) => u.trim()).filter(Boolean);
    if (validUrls.length === 0) {
      submittingRef.current = false;
      return;
    }

    setScraping(true);
    submittingRef.current = false; // React state now owns the disabled guard
    setScrapeLogs([]);
    setScrapeResult(null);
    setShowReview(false);
    setStagedCourses([]);
    setStopping(false);
    setAwaitingApproval(null);

    const uniBody: Record<string, unknown> = {};

    if (selectedUni && selectedUni !== ALL) {
      // ── Existing university selected ──────────────────────────────────────
      uniBody.universityId = parseInt(selectedUni);
      const uni = uniData?.data?.find((u) => String(u.id) === selectedUni);
      if (uni) setScrapeUniName(uni.name);
    } else {
      // ── Create New University ─────────────────────────────────────────────
      // Validate all required fields before any network call.
      if (!newUniName.trim()) {
        setScrapeLogs([{ event: "error", message: "University Name is required to create a new university." }]);
        setScraping(false);
        return;
      }
      if (!newUniCountry.trim()) {
        setScrapeLogs([{ event: "error", message: "Country is required to create a new university." }]);
        setScraping(false);
        return;
      }
      if (!newUniCity.trim()) {
        setScrapeLogs([{ event: "error", message: "City is required to create a new university." }]);
        setScraping(false);
        return;
      }

      // Step 1: Create the university record, then use its id for the scrape.
      setScrapeLogs([{ event: "status", message: `Creating university "${newUniName}"…` }]);
      let createdId: number | null = null;
      try {
        const createResp = await fetch("/api/universities", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name: newUniName.trim(),
            website: validUrls[0],
            country: newUniCountry.trim(),
            city: newUniCity.trim(),
          }),
        });

        if (createResp.status === 409) {
          // University already exists — extract id from the 409 detail body.
          const errData = await createResp.json() as { detail?: { id?: number; name?: string; message?: string } };
          createdId = errData?.detail?.id ?? null;
          const existingName = errData?.detail?.name ?? newUniName;
          if (createdId) {
            setScrapeLogs((prev) => [
              ...prev,
              { event: "status", message: `University already exists as "${existingName}" (id=${createdId}). Using existing record.` },
            ]);
          } else {
            setScrapeLogs([{ event: "error", message: errData?.detail?.message ?? "University already exists but could not retrieve its ID." }]);
            setScraping(false);
            return;
          }
        } else if (!createResp.ok) {
          const msg = await getFetchErrorMessage(createResp);
          setScrapeLogs([{ event: "error", message: `Failed to create university: ${msg}` }]);
          setScraping(false);
          return;
        } else {
          const created = await createResp.json() as { id: number; name: string };
          createdId = created.id;
          setScrapeLogs((prev) => [
            ...prev,
            { event: "status", message: `University "${created.name}" created (id=${createdId}). Starting scrape…` },
          ]);
        }
      } catch (err) {
        setScrapeLogs([{ event: "error", message: `Network error creating university: ${(err as Error).message}` }]);
        setScraping(false);
        return;
      }

      uniBody.universityId = createdId;
      setScrapeUniName(newUniName.trim());
    }

    if (feePageUrl.trim()) uniBody.feePage = feePageUrl.trim();
    if (requirementsPageUrl.trim()) uniBody.requirementsPage = requirementsPageUrl.trim();
    if (scholarshipPageUrl.trim()) uniBody.scholarshipPage = scholarshipPageUrl.trim();
    if (academicRequirementsPageUrl.trim()) uniBody.academicRequirementsPage = academicRequirementsPageUrl.trim();
    if (defaultStudyMode.trim()) uniBody.defaultStudyMode = defaultStudyMode.trim();
    if (fastMode) uniBody.fastMode = true;
    uniBodyRef.current = uniBody;

    // Queue remaining URLs (all except the first)
    urlQueueRef.current = validUrls.slice(1);
    if (validUrls.length > 1) {
      setUrlQueueProgress({ current: 1, total: validUrls.length });
    } else {
      setUrlQueueProgress(null);
    }

    try {
      setScrapeLogs((prev) => [...prev, { event: "status", message: "Scraping started in background…" }].slice(-MAX_SCRAPE_LOG_LINES));
      setScrapeStartTime(Date.now());
      const jobId = await startSingleJob(validUrls[0]);
      if (jobId) {
        pollJobStatus(jobId);
      } else {
        setScraping(false);
      }
    } catch (err) {
      setScrapeLogs([{ event: "error", message: (err as Error).message }].slice(-MAX_SCRAPE_LOG_LINES));
      setScraping(false);
    }
  }, [scrapeUrls, feePageUrl, requirementsPageUrl, scholarshipPageUrl, academicRequirementsPageUrl, defaultStudyMode, fastMode, selectedUni, newUniName, newUniCountry, newUniCity, startSingleJob, pollJobStatus, uniData]);

  useEffect(() => {
    if (!scraping && activeJobId) {
      sessionStorage.removeItem("activeScrapeJob");
    }
  }, [scraping, activeJobId]);

  const handleApproveSelected = async (explicitIds?: number[]) => {
    if (campusLoadBusy.current) return;
    if (!reviewJobId || (selectedIds.size === 0 && !explicitIds?.length) || approving || approvalInFlight.current) return;
    const ids = stagedCourses.filter(c => explicitIds ? explicitIds.includes(c.id) : selectedIds.has(c.id)).map(c => c.id);
    if (ids.length === 0) return;
    const blockedGroups = groupLegacyCampusRows(stagedCourses).filter(group =>
      blockedApprovalIds(group.members, group.ids).length > 0);
    const skipped = new Set(blockedGroups.flatMap(group => group.ids.filter(id => ids.includes(id))));
    const safeIds = ids.filter(id => !skipped.has(id));
    if (safeIds.length === 0) {
      toast({ title: "Approval blocked", description: `${skipped.size} review entries left pending. ${PART_TIME_APPROVAL_REASON}`, variant: "destructive" });
      return;
    }
    const requested = new Set(safeIds);
    const batches = groupLegacyCampusRows(stagedCourses)
      .map(group => group.ids.filter(id => requested.has(id)))
      .filter(batch => batch.length > 0);

    // Submit every selected member together for explicitly-linked campus groups;
    // the endpoint can resolve sibling rows and reports per-ID partial failures.
    approvalInFlight.current = true;
    setApproving(true);
    setApproveProgress({ done: 0, total: batches.length });
    try {
      const approvedIds = new Set<number>();
      const failures: ApprovalFailure[] = [];
      let approvedCourseCount = 0;
      let cursor = 0;
      let done = 0;
      // Limit parallel requests so an entire scrape cannot exceed the proxy timeout.
      await Promise.all(Array.from({ length: Math.min(2, batches.length) }, async () => {
        while (cursor < batches.length) {
          const batch = batches[cursor++];
          try {
            const res = await fetch("/api/scrape/staged/approve-selected", {
              method: "POST",
              credentials: "include",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ courseIds: batch, force: false }),
            });
            if (!res.ok) throw new Error(await getFetchErrorMessage(res));
            const data = await readResponseJson<{
              approvedIds: number[]; approvedCount: number; splitCount?: number;
              failed: ApprovalFailure[]; attempted: number;
            }>(res);
            if (!data || !Array.isArray(data.approvedIds) || !Number.isInteger(data.approvedCount)
              || !Array.isArray(data.failed) || data.attempted !== batch.length) {
              throw new Error("The server returned an invalid approval response. Refresh before trying again.");
            }
            const successful = data.approvedIds.filter(id => requested.has(id));
            successful.forEach(id => approvedIds.add(id));
            if (batch.every(id => data.approvedIds.includes(id))) approvedCourseCount++;
            for (const id of batch) {
              if (!data.approvedIds.includes(id)) {
                const failure = data.failed.find(item => item.id === id);
                const reasonCode = failure?.reasonCode && Object.hasOwn(QUALIFICATION_APPROVAL_GUIDANCE, failure.reasonCode)
                  ? failure.reasonCode : undefined;
                const serverError = failure?.error?.trim();
                failures.push({
                  id,
                  reasonCode,
                  evidenceKey: stagedCourses.find(course => course.id === id)
                    ? approvalEvidenceKey(stagedCourses.find(course => course.id === id)!) : undefined,
                  error: reasonCode
                    ? QUALIFICATION_APPROVAL_GUIDANCE[reasonCode]
                    : (serverError || "Approval not confirmed. Review staged evidence before retrying."),
                });
              }
            }
          } catch (error) {
            batch.forEach(id => failures.push({ id, error: "Approval request failed. Refresh before retrying." }));
          } finally {
            done++;
            setApproveProgress({ done, total: batches.length });
          }
        }
      }));
      const remaining = new Set(ids.filter(id => !approvedIds.has(id)));
      const nextSelection = new Set([
        ...remaining,
        ...(explicitIds ? [...selectedIds].filter(id => !requested.has(id)) : []),
      ]);
      approvalFailureGeneration.current++;
      setApprovalFailures(previous => [...previous.filter(failure => !requested.has(failure.id)), ...failures]);
      setStagedCourses(prev => prev.filter(course => !approvedIds.has(course.id)));
      setSelectedIds(nextSelection);
      const refreshed = await loadStagedCourses(reviewJobId, false);
      setSelectedIds(new Set([...nextSelection].filter(id => stagedCoursesRef.current.some(course => course.id === id))));
      fetchJobs();
      if (uniData?.data) {
        void refreshUniversityCoverage().catch(error => toast({
          title: "Coverage unavailable", description: String(error), variant: "destructive",
        }));
      }
      const groupedReasons = Array.from(
        failures.reduce((acc, f) => {
          const msg = (f.error || "Unknown reason").trim();
          acc.set(msg, (acc.get(msg) || 0) + 1);
          return acc;
        }, new Map<string, number>()).entries()
      ).map(([msg, count]) => (count > 1 ? `${msg} (${count})` : msg));
      const skippedTotal = remaining.size;
      toast({
        title: skippedTotal > 0
          ? (approvedCourseCount === 0
            ? `0 courses approved — ${skippedTotal} skipped`
            : `${approvedCourseCount} course${approvedCourseCount === 1 ? "" : "s"} approved, ${skippedTotal} skipped`)
          : `${approvedCourseCount} course${approvedCourseCount === 1 ? "" : "s"} approved`,
        description: [
          skipped.size > 0 ? `${skipped.size} skipped: ${PART_TIME_APPROVAL_REASON} Groups containing a blocked campus remain pending.` : "",
          skippedTotal > 0 ? `${skippedTotal} row${skippedTotal === 1 ? "" : "s"} skipped: ${groupedReasons.slice(0, 4).join(" · ") || "Refresh and review their source data."}` : "",
          !refreshed ? "Review could not be refreshed; reload the page to see current rows." : "",
        ].filter(Boolean).join(" ") || "Selected courses were published successfully.",
        ...((skippedTotal > 0 || !refreshed) ? { variant: "destructive" as const } : {}),
      });
    } catch (error) {
      toast({ title: "Approval could not finish", description: error instanceof Error ? error.message : "Refresh and try again.", variant: "destructive" });
    } finally {
      approvalInFlight.current = false;
      setApproving(false);
      setApproveProgress(null);
    }
  };

  const handleRejectSelected = async () => {
    if (selectedIds.size === 0) return;
    setRejectingIds(Array.from(selectedIds));
  };

  const handleApproveSingle = async (id: number, memberIds: number[] = [id]) => {
    if (blockedApprovalIds(stagedCourses, memberIds).length) {
      toast({ title: "Approval blocked", description: PART_TIME_APPROVAL_REASON, variant: "destructive" });
      return;
    }
    if (memberIds.length > 1) {
      await handleApproveSelected(memberIds);
      return;
    }
    if (campusLoadBusy.current) return;
    setApprovingId(id);
    try {
      const res = await fetch(`/api/scrape/staged/${id}/approve`, { method: "POST" });
      if (res.ok) {
        setStagedCourses((prev) => prev.filter((c) => c.id !== id));
        setSelectedIds((prev) => { const n = new Set(prev); n.delete(id); return n; });
      } else {
        toast({ title: "Could not publish", description: await getFetchErrorMessage(res), variant: "destructive" });
      }
    } catch (error) {
      toast({ title: "Could not publish", description: error instanceof Error ? error.message : "Approval request failed.", variant: "destructive" });
    }
    setApprovingId(null);
  };

  const handleRejectSingle = async (ids: number[]) => {
    setRejectingIds(ids);
  };

  const [clearingRejected, setClearingRejected] = useState(false);
  const [bulkRejecting, setBulkRejecting] = useState(false);
  const [fixingSelected, setFixingSelected] = useState(false);
  const [analyzingFix, setAnalyzingFix] = useState(false);
  const [fixProgress, setFixProgress] = useState<{ completed: number; total: number } | null>(null);
  const [showBulkRejectDialog, setShowBulkRejectDialog] = useState(false);
  const [showFixPreviewDialog, setShowFixPreviewDialog] = useState(false);
  const [showFixResultsDialog, setShowFixResultsDialog] = useState(false);
  const [fixAnalysis, setFixAnalysis] = useState<FixAnalysis | null>(null);
  const [fixResults, setFixResults] = useState<FixResults | null>(null);
  const [bulkFixJob, setBulkFixJob] = useState<BulkFixJob | null>(null);
  const bulkFixJobRef = useRef<BulkFixJob | null>(null);
  bulkFixJobRef.current = bulkFixJob;
  const [bulkFixRefreshError, setBulkFixRefreshError] = useState<string | null>(null);
  const [forceFields, setForceFields] = useState<string[]>([]);
  const [forceReasons, setForceReasons] = useState<Record<string, string>>({});
  const [cleaningNames, setCleaningNames] = useState(false);
  const [requirementRecoveryRequest, setRequirementRecoveryRequest] = useState(0);
  const [requirementReportJobId, setRequirementReportJobId] = useState<string | null>(null);
  const [requirementRecoveryCourses, setRequirementRecoveryCourses] = useState<CourseReportPrefillCourse[]>([]);
  const reportEnglishSourceGap = (course: StagedCourse, gap: EnglishSourceGap) => {
    setRequirementReportJobId(reviewJobId);
    setRequirementRecoveryCourses([englishSourceGapReportPrefill(course, gap)]);
    setRequirementRecoveryRequest((request) => request + 1);
  };
  const reportNewDurationSource = (course: StagedCourse) => {
    setRequirementReportJobId(reviewJobId);
    setRequirementRecoveryCourses([durationReportPrefill(course)]);
    setRequirementRecoveryRequest((request) => request + 1);
  };
  const allSelectedDurationsUnpublished = stagedCourses.some((course) => selectedIds.has(course.id))
    && stagedCourses.filter((course) => selectedIds.has(course.id))
      .every((course) => course.durationReviewStatus?.status === "confirmed_unpublished");
  const actionableFixIssues = fixAnalysis?.issues.filter(
    (issue) => issue.field !== "duration"
      || (!allSelectedDurationsUnpublished && issue.missing > (issue.confirmed_unpublished ?? 0)),
  ) ?? [];

  const resetForcedFixFields = () => {
    setForceFields([]);
    setForceReasons({});
  };

  const handleBulkRejectAll = async () => {
    if (!selectedUni || selectedUni === ALL) return;
    const uniId = parseInt(selectedUni);
    if (isNaN(uniId)) return;
    setBulkRejecting(true);
    try {
      const res = await fetch(`/api/scrape/staged/bulk-reject/${uniId}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ reason: "bulk_reset" }),
      });
      if (res.ok) {
        const data = await readResponseJson<{ rejected: number }>(res);
        toast({
          title: `Bulk rejected ${data?.rejected ?? 0} courses`,
          description: "All pending courses rejected. Run a new scrape to get fresh data.",
        });
        setShowBulkRejectDialog(false);
        if (reviewJobId) await loadStagedCourses(reviewJobId);
      } else {
        toast({ title: "Bulk reject failed", description: await getFetchErrorMessage(res), variant: "destructive" });
      }
    } catch {
      toast({ title: "Bulk reject failed", description: "Network error", variant: "destructive" });
    }
    setBulkRejecting(false);
  };

  const handleClearRejected = async () => {
    if (!selectedUni || selectedUni === ALL) return;
    const uniId = parseInt(selectedUni);
    if (isNaN(uniId)) return;
    setClearingRejected(true);
    try {
      const res = await fetch(`/api/scrape/staged/clear-rejected/${uniId}`, { method: "POST" });
      if (res.ok) {
        const { deleted } = await res.json();
        toast({ title: `Cleared ${deleted} rejected course(s)`, description: "You can now re-scrape and they will appear in staging again." });
      } else {
        toast({ title: "Failed to clear rejected courses", description: await getFetchErrorMessage(res), variant: "destructive" });
      }
    } catch {
      toast({ title: "Failed to clear rejected courses", description: "Network error", variant: "destructive" });
    }
    setClearingRejected(false);
  };

  const handleCleanCourseNames = async () => {
    if (!selectedUni || selectedUni === ALL) return;
    const uniId = parseInt(selectedUni);
    if (isNaN(uniId)) return;
    setCleaningNames(true);
    try {
      const res = await fetch("/api/scrape/clean-course-names", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ universityId: uniId }),
      });
      if (res.ok) {
        const data = await res.json();
        if (data.cleaned > 0) {
          toast({
            title: `Cleaned ${data.cleaned} course name(s)`,
            description: `University-name suffixes removed from ${data.cleaned} of ${data.total} staged courses.`,
          });
          if (reviewJobId) await loadStagedCourses(reviewJobId);
        } else {
          toast({ title: "No course names needed cleaning", description: `All ${data.total} course names are already clean.` });
        }
      } else {
        toast({ title: "Clean failed", description: await getFetchErrorMessage(res), variant: "destructive" });
      }
    } catch {
      toast({ title: "Clean failed", description: "Network error", variant: "destructive" });
    }
    setCleaningNames(false);
  };

  const _FIX_ANALYZE_BATCH = 50;
  const loadFixAnalysis = useCallback(async (ids: number[], universityId: number): Promise<FixAnalysis> => {
    const chunks: number[][] = [];
    for (let i = 0; i < ids.length; i += _FIX_ANALYZE_BATCH) {
      chunks.push(ids.slice(i, i + _FIX_ANALYZE_BATCH));
    }

    const merged: FixAnalysis = { total: 0, courses_with_url: 0, issues: [] };
    const issueMap = new Map<string, FixIssue>();
    for (const chunk of chunks) {
      const res = await fetch("/api/scrape/staged/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        cache: "no-store",
        body: JSON.stringify({ ids: chunk, universityId }),
      });
      if (!res.ok) throw new Error(await getFetchErrorMessage(res));
      const part: FixAnalysis = await res.json();
      merged.total += part.total;
      merged.courses_with_url += part.courses_with_url;
      for (const issue of part.issues) {
        const existing = issueMap.get(issue.field);
        if (existing) {
          const combinedTotal = existing.total + issue.total;
          const combinedMissing = existing.missing + issue.missing;
          issueMap.set(issue.field, {
            ...existing,
            total: combinedTotal,
            missing: combinedMissing,
            confirmed_unpublished: (existing.confirmed_unpublished ?? 0) + (issue.confirmed_unpublished ?? 0),
            current_pct: combinedTotal > 0 ? Math.round(100 * (1 - combinedMissing / combinedTotal)) : 100,
            expected_fill_pct: Math.round((existing.expected_fill_pct + issue.expected_fill_pct) / 2),
          });
        } else {
          issueMap.set(issue.field, { ...issue });
        }
      }
    }
    merged.issues = Array.from(issueMap.values());
    return merged;
  }, []);

  const reviewUniversityId = () => {
    if (selectedUni && selectedUni !== ALL) {
      const explicitId = Number(selectedUni);
      if (Number.isInteger(explicitId)) return explicitId;
    }
    const ids = new Set(
      stagedCourses
        .filter((course) => selectedIds.has(course.id))
        .map((course) => course.universityId),
    );
    return ids.size === 1 ? Array.from(ids)[0] : null;
  };

  const handleFixSelected = async () => {
    if (selectedIds.size === 0) return;
    const uniId = reviewUniversityId();
    if (uniId == null) {
      toast({
        title: "Fix unavailable",
        description: "Could not determine the university for the selected review rows. Refresh the review and try again.",
        variant: "destructive",
      });
      return;
    }
    const ids = Array.from(selectedIds);
    resetForcedFixFields();
    setAnalyzingFix(true);
    toast({
      title: `Checking ${ids.length} selected course${ids.length === 1 ? "" : "s"}…`,
      description: "The repair preview will open when the check is complete.",
    });
    try {
      const merged = await loadFixAnalysis(ids, uniId);
      setFixAnalysis(merged);
      setShowFixPreviewDialog(true);
    } catch (error) {
      toast({
        title: "Analysis failed",
        description: error instanceof Error ? error.message : "Network error — check your connection.",
        variant: "destructive",
      });
    }
    setAnalyzingFix(false);
  };

  const handleConfirmFix = async () => {
    if (!fixAnalysis) return;
    const missingForceReason = forceFields.some((field) => !forceReasons[field]?.trim());
    if (missingForceReason) {
      toast({
        title: "Correction reason required",
        description: "Add a correction reason for every field you choose to overwrite.",
        variant: "destructive",
      });
      return;
    }
    const uniId = reviewUniversityId();
    if (uniId == null) {
      toast({ title: "Fix unavailable", description: "Refresh the review and try again.", variant: "destructive" });
      return;
    }
    const ids = Array.from(selectedIds);
    const requirementTargets = stagedCourses
      .filter((course) => selectedIds.has(course.id))
      .flatMap(requirementRepairFields);
    setFixingSelected(true);
    setFixProgress({ completed: 0, total: ids.length });
    try {
      const res = await fetch("/api/scrape/staged/fix-jobs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({
          ids,
          smart: true,
          universityId: uniId,
          sourceJobId: reviewJobId,
          targetFields: Array.from(new Set([
            ...actionableFixIssues.map((issue) => issue.field),
            ...requirementTargets,
            ...forceFields,
          ])),
          forceFields,
          forceReasons: Object.fromEntries(
            forceFields.map((field) => [field, forceReasons[field].trim()]),
          ),
        }),
      });
      if (!res.ok) throw new Error(await getFetchErrorMessage(res));
      const job: BulkFixJob = await res.json();
      setBulkFixJob(job);
      localStorage.setItem("activeBulkFixJob", job.jobId);
      localStorage.setItem(`bulkFixBefore:${job.jobId}`, JSON.stringify(fixAnalysis.issues));
      localStorage.setItem(`bulkFixUniversity:${job.jobId}`, String(uniId));
      setFixProgress({ completed: job.processed, total: job.total });
      toast({
        title: "Fix started in the background",
        description: "You can close this page and return later without stopping it.",
      });
    } catch {
      toast({ title: "Fix failed to start", description: "Check your connection and try again.", variant: "destructive" });
      setFixingSelected(false);
      setFixProgress(null);
    }
  };

  const openCompletedFixResults = async (
    job: BulkFixJob,
    beforeIssues: FixIssue[] = [],
  ) => {
    if (!beforeIssues.length) {
      try {
        beforeIssues = JSON.parse(localStorage.getItem(`bulkFixBefore:${job.jobId}`) ?? "[]");
      } catch { beforeIssues = []; }
    }
    const valueUpdatedFields = new Set<string>();
    const provenanceOnlyFields = new Set<string>();
    mergeReextractFieldResults({ valueUpdatedFields, provenanceOnlyFields }, job.results);
    const resultIds = job.results
      .map((result) => Number(result.id))
      .filter((id) => Number.isInteger(id));
    const savedUniversity = Number(localStorage.getItem(`bulkFixUniversity:${job.jobId}`));
    const uniId = job.universityId ?? (savedUniversity > 0 ? savedUniversity : reviewUniversityId());
    let afterIssues: FixIssue[] = [];
    let afterAnalysisComplete = false;
    if (resultIds.length > 0 && uniId != null) {
      try {
        afterIssues = (await loadFixAnalysis(resultIds, uniId)).issues;
        afterAnalysisComplete = true;
      } catch {
        // Do not claim target-field success without a fresh comparison.
      }
    }
    setFixResults({
      smart: job.smart,
      courseResults: job.results,
      attempted: job.attempted,
      notAttempted: job.notAttempted,
      alreadyResolved: job.alreadyResolved,
      total: job.total,
      updated: job.completed,
      skipped: job.skipped ?? 0,
      errors: job.failed,
      noProgressResults: unchangedFixResults(job.results, job.targetFields?.length
        ? job.targetFields : beforeIssues.map((issue) => issue.field))
        .map((result) => ({
          id: result.id,
          courseName: result.course_name,
          reason: result.reason,
        })),
      failedResults: job.results
        .filter((result) => result.outcome === "failed")
        .map((result) => ({
          id: result.id,
          courseName: result.course_name,
          error: result.error ?? result.reason,
          checkedUrl: result.english_gap?.checked_url ?? null,
        })),
      valueUpdatedFields: Array.from(valueUpdatedFields).sort(),
      provenanceOnlyFields: Array.from(provenanceOnlyFields).sort(),
      beforeIssues,
      afterIssues,
      afterAnalysisComplete,
      requestedFields: job.targetFields?.length
        ? job.targetFields
        : beforeIssues.map((issue) => issue.field),
    });
    setShowFixResultsDialog(true);
  };

  useEffect(() => {
    const savedJobId = localStorage.getItem("activeBulkFixJob");
    if (!savedJobId) return;
    let cancelled = false;
    fetch(`/api/scrape/staged/fix-jobs/${savedJobId}`, {
      credentials: "include",
      cache: "no-store",
    })
      .then((res) => res.ok ? res.json() : null)
      .then((job: BulkFixJob | null) => {
        if (cancelled || !job?.jobId || !job.status || (reviewJobId && job.sourceJobId !== reviewJobId)) return;
        setBulkFixJob(current => preferFreshRepair(current, job));
        if (["queued", "running"].includes(job.status)) {
          setFixingSelected(true);
          setFixProgress({ completed: job.processed, total: job.total });
        }
      })
      .catch(() => {});
    return () => { cancelled = true; };
  }, [reviewJobId]);

  useEffect(() => {
    if (!reviewJobId || stagedCourses.length === 0) return;
    setBulkFixJob((current) => current?.sourceJobId === reviewJobId ? current : null);
    setBulkFixRefreshError(null);
    const universityId = stagedCourses[0]?.universityId;
    if (!universityId) return;
    return startVisiblePolling(async signal => {
        const res = await fetch(`/api/scrape/staged/fix-jobs?universityId=${universityId}&sourceJobId=${encodeURIComponent(reviewJobId)}`, {
          credentials: "include", cache: "no-store", signal,
        });
        if (!res.ok) throw new Error("Could not refresh the latest repair progress. Showing the last known result.");
        const job: BulkFixJob | null = await res.json();
        if (signal.aborted) return;
        setBulkFixRefreshError(null);
        if (job?.jobId && job.status && job.sourceJobId === reviewJobId) {
          setBulkFixJob(current => preferFreshRepair(current, job));
          localStorage.setItem("activeBulkFixJob", job.jobId);
        }
      }, 15000, () => setBulkFixRefreshError(
        "Could not refresh the latest repair progress. Showing the last known result."), true);
  }, [reviewJobId, stagedCourses.length, stagedCourses[0]?.universityId]);

  useEffect(() => {
    if (!bulkFixJob) return;
    const running = ["queued", "running"].includes(bulkFixJob.status);
    setFixingSelected(running);
    setFixProgress(running ? { completed: bulkFixJob.processed, total: bulkFixJob.total } : null);
  }, [bulkFixJob?.jobId, bulkFixJob?.status, bulkFixJob?.processed, bulkFixJob?.total]);

  useEffect(() => {
    if (!bulkFixJob || !["queued", "running"].includes(bulkFixJob.status)) return;
    const controller = new AbortController();
    const timer = window.setInterval(async () => {
      try {
        const res = await fetch(`/api/scrape/staged/fix-jobs/${bulkFixJob.jobId}`, {
          credentials: "include",
          cache: "no-store",
          signal: controller.signal,
        });
        if (!res.ok) return;
        const job: BulkFixJob = await res.json();
        if (controller.signal.aborted || job.sourceJobId !== bulkFixJob.sourceJobId
          || job.jobId !== bulkFixJobRef.current?.jobId
          || preferFreshRepair(bulkFixJobRef.current, job) !== job) return;
        setBulkFixJob(current => preferFreshRepair(current, job));
        if (!["queued", "running"].includes(job.status)) {
          window.clearInterval(timer);
          await openCompletedFixResults(job);
          setFixingSelected(false);
          setFixProgress(null);
          setShowFixPreviewDialog(false);
          resetForcedFixFields();
          if (reviewJobId) void loadStagedCourses(reviewJobId);
        }
      } catch {
        // The durable worker continues; polling resumes on the next tick.
      }
    }, 2000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [bulkFixJob?.jobId, bulkFixJob?.status, fixAnalysis?.issues, loadFixAnalysis, loadStagedCourses, reviewJobId]);

  const handleDedupPending = async () => {
    if (!selectedUni || selectedUni === ALL) return;
    const uniId = parseInt(selectedUni);
    if (isNaN(uniId)) return;
    try {
      const res = await fetch(`/api/scrape/staged/dedup/${uniId}`, { method: "POST" });
      if (res.ok) {
        const { deleted } = await res.json();
        if (deleted > 0 && reviewJobId) await loadStagedCourses(reviewJobId, false);
        toast({ title: `Removed ${deleted} duplicate course(s)`, description: "The list now shows only the newest copy of each course." });
      } else {
        toast({ title: "Dedup failed", description: await getFetchErrorMessage(res), variant: "destructive" });
      }
    } catch {
      toast({ title: "Dedup failed", description: "Could not clean up duplicates. Please try again.", variant: "destructive" });
    }
  };

  const submitReject = async () => {
    if (!rejectingIds || rejectingIds.length === 0 || !rejectReason.trim()) return;
    setRejectSubmitting(true);
    try {
      const errors: string[] = [];
      for (const id of rejectingIds) {
        const res = await fetch(`/api/scrape/staged/${id}/reject`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            reason: rejectReason.trim(),
            fieldKey: rejectFieldKey === "general" ? null : rejectFieldKey,
          }),
        });
        if (!res.ok) {
          errors.push(`Course ${id}: ${await getFetchErrorMessage(res)}`);
        }
      }
      if (errors.length > 0) {
        toast({ title: `${errors.length} reject(s) failed`, description: errors[0], variant: "destructive" });
      } else {
        toast({ title: `${rejectingIds.length} course(s) rejected`, description: "Feedback saved." });
      }
      setRejectingIds(null);
      setRejectReason("");
      setRejectFieldKey("general");
      if (reviewJobId) await loadStagedCourses(reviewJobId);
    } catch (err) {
      toast({ title: "Unexpected error", description: String(err), variant: "destructive" });
    } finally {
      setRejectSubmitting(false);
    }
  };

  const handleOpenReview = async (id: number) => {
    try {
      const res = await fetch(`/api/scrape/staged/${id}/review`);
      if (!res.ok) {
        if (res.status === 404) {
          // Course was hard-deleted by cross-job dedup when a newer scrape
          // restaged the same URL. Remove it from the stale list so the user
          // stops seeing it, and show a clear explanation.
          setStagedCourses((prev) => prev.filter((c) => c.id !== id));
          toast({
            title: "Course superseded",
            description: "This course was replaced by data from a newer scrape. It has been removed from the list.",
          });
        } else {
          toast({ title: "Could not load review", description: await getFetchErrorMessage(res), variant: "destructive" });
        }
        return;
      }
      const data = await readResponseJson<CourseReviewPayload>(res);
      if (data) setReviewDetail(data);
    } catch {}
  };

  const refreshFeeCourse = async (id: number, version: number) => {
    const jobId = reviewJobIdRef.current;
    if (!jobId) throw new Error("No review job is open.");
    const res = await fetch(`/api/scrape/staged/${encodeURIComponent(jobId)}?view=summary&scope=university`, { credentials: "include", cache: "no-store" });
    if (!res.ok) throw new Error(await getFetchErrorMessage(res));
    const payload = await readResponseJson<StagedCourse[] | { courses: StagedCourse[] }>(res);
    if (reviewJobIdRef.current !== jobId || qualityRefreshVersion.current[id] !== version) return;
    const courses = Array.isArray(payload) ? payload : payload?.courses ?? [];
    const fresh = courses.find(c => c.id === id);
    if (!fresh) throw new Error("Course is no longer pending review.");
    const normalized = normalizeStagedCourse(fresh);
    if (!normalized.courseQuality) throw new Error("The refreshed course has no quality feedback.");
    setApprovalFailures(prev => prev.filter(failure => failure.id !== id));
    setStagedCourses(prev => prev.map(c => c.id === id ? normalized : c));
    setEditingCourse(prev => prev?.id === id
      ? { ...prev, courseQuality: normalized.courseQuality } : prev);
  };

  const retryCourseQuality = async (id: number) => {
    const version = beginQualityRefresh(id);
    const jobId = reviewJobIdRef.current;
    try {
      await refreshFeeCourse(id, version);
      if (reviewJobIdRef.current !== jobId || qualityRefreshVersion.current[id] !== version) return;
      setQualityRefreshState(prev => {
        const next = { ...prev };
        delete next[id];
        return next;
      });
    } catch (error) {
      if (reviewJobIdRef.current !== jobId || qualityRefreshVersion.current[id] !== version) return;
      setQualityRefreshState(prev => ({ ...prev, [id]: "unavailable" }));
      throw error;
    }
  };

  const openEditCourse = async (course: StagedCourse) => {
    editRequest.current?.abort();
    // A continuation Review can show rows owned by ancestor jobs. The row's
    // own job fences detail; the currently open Review job guards navigation.
    const reviewJobAtStart = reviewJobIdRef.current;
    // The displayed multi-campus course is a clone with joined locations.
    // Track its underlying persisted row rather than the displayed object;
    // replacing the list on refresh invalidates this request.
    const listRequestAtStart = campusRequest.current;
    const sourceRow = stagedCoursesRef.current.find(row =>
      row.id === course.id && row.scrapeJobId === course.scrapeJobId
      && row.universityId === course.universityId);
    // A summary has no rawData. Never submit a summary as a complete PUT.
    const controller = new AbortController();
    editRequest.current = controller;
    setEditLoadingId(course.id);
    try {
      const params = new URLSearchParams({
        jobId: course.scrapeJobId, universityId: String(course.universityId),
      });
      const res = await fetch(`/api/scrape/staged/${course.id}/evidence?${params}`, {
        credentials: "include", cache: "no-store", signal: controller.signal,
      });
      if (!res.ok) throw new Error(await getFetchErrorMessage(res));
      const payload = await readResponseJson<{ course: StagedCourse }>(res);
      if (!payload?.course || payload.course.id !== course.id
        || payload.course.scrapeJobId !== course.scrapeJobId
        || payload.course.universityId !== course.universityId) throw new Error("Invalid course detail response.");
      if (!controller.signal.aborted && sourceRow && editRequest.current === controller
        && reviewJobIdRef.current === reviewJobAtStart
        && campusRequest.current === listRequestAtStart
        && stagedCoursesRef.current.some(row => row === sourceRow)) {
        const loaded = normalizeStagedCourse(payload.course);
        const draftKey = reviewer?.id != null && reviewJobAtStart
          ? courseDraftKey(reviewer.id, reviewJobAtStart, loaded) : null;
        editSession.current = { courseId: course.id, draftKey, reviewerId: reviewer?.id ?? null };
        setEditSaveError(null);
        setEditSaving(false);
        setLoadedEditCourse(loaded);
        setRecoverableDraft(draftKey ? readCourseDraft(draftKey, loaded) : null);
        setConfirmDiscardEdit(false);
        setEditingCourse(loaded);
      }
    } catch (error) {
      if (!controller.signal.aborted) toast({
        title: "Could not load course for editing",
        description: error instanceof Error ? error.message : String(error), variant: "destructive",
      });
    } finally {
      if (editRequest.current === controller) setEditLoadingId(null);
    }
  };

  const handleFeeCourseUpdated = (updated: FeeVariantCarrier & { id: number }) => {
    const course = normalizeStagedCourse(updated as StagedCourse);
    setApprovalFailures(prev => prev.filter(failure => failure.id !== course.id));
    setStagedCourses(prev => prev.map(c => c.id === course.id ? { ...course, courseQuality: undefined } : c));
    setLoadedEditCourse(prev => prev?.id === course.id ? applySavedFeeFields(prev, course) : prev);
    setEditingCourse(prev => prev?.id === course.id ? applySavedFeeFields(prev, course) : prev);
    void retryCourseQuality(course.id).catch(err => {
      toast({ title: "Fee saved, but refresh failed", description: String(err), variant: "destructive" });
    });
    fetchJobs();
  };

  const handleSaveEdit = async () => {
    if (!editingCourse || editSaving) return;
    const session = editSession.current;
    if (!session || session.courseId !== editingCourse.id) return;
    const editedId = session.courseId;
    const isCurrentEdit = () => editSession.current === session;
    setEditSaving(true);
    setEditSaveError(null);
    const feeProtected = !!feeVariantAuthority(editingCourse);
    const original = stagedCourses.find(c => c.id === editingCourse.id);
    const editPayload = feeProtected && original
      ? { ...editingCourse, internationalFee: original.internationalFee, currency: original.currency,
          feeTerm: original.feeTerm, feeYear: original.feeYear, feeSelection: original.feeSelection }
      : editingCourse;
    let serverRejected = false;
    try {
      const res = await fetch(`/api/scrape/staged/${editedId}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(editPayload),
      });
      if (!res.ok) {
        serverRejected = true;
        throw new Error(await getFetchErrorMessage(res));
      }
      const data = await readResponseJson<{ course?: StagedCourse }>(res);
      if (!isCurrentEdit()) return;
      const updatedCourse = data?.course ?? { ...editPayload, lastQualificationApproval: null };
      const version = beginQualityRefresh(editedId);
      setApprovalFailures(prev => prev.filter(failure => failure.id !== editedId));
      setStagedCourses((prev) => prev.map((c) => c.id === editedId ? { ...updatedCourse, courseQuality: undefined } : c));
      closeEditCourse();
      if (reviewJobId) {
        const jobId = reviewJobId;
        void loadStagedCourses(jobId).then(refreshed => {
          if (reviewJobIdRef.current !== jobId || qualityRefreshVersion.current[editedId] !== version) return;
          const current = stagedCoursesRef.current.find(course => course.id === editedId);
          setQualityRefreshState(prev => {
            const next = { ...prev };
            if (refreshed && (!current || current.courseQuality)) delete next[editedId];
            else next[editedId] = "unavailable";
            return next;
          });
        });
      } else {
        setQualityRefreshState(prev => ({ ...prev, [editedId]: "unavailable" }));
      }
    } catch (error) {
      if (isCurrentEdit()) setEditSaveError({
        title: serverRejected ? "Changes not saved." : "Could not confirm save.",
        message: error instanceof Error ? error.message : String(error),
      });
    } finally {
      if (isCurrentEdit()) setEditSaving(false);
    }
  };

  const toggleSelect = (id: number) => {
    setSelectedIds((prev) => {
      const n = new Set(prev);
      if (n.has(id)) n.delete(id); else n.add(id);
      return n;
    });
  };

  // Select-all only ever covers the rows currently shown: hidden (filtered
  // out) courses must never become targets of Approve, Reject or Fix.
  const visibleCourseIds = useCallback((courses: StagedCourse[]) => englishGapOnly
    ? englishGapGroupIds(courses)
    : courses.map((course) => course.id), [englishGapOnly]);
  const toggleAll = () => {
    const visible = visibleCourseIds(stagedCourses);
    if (visible.length > 0 && visible.every((id) => selectedIds.has(id))) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(visible));
    }
  };
  const changeEnglishGapFilter = (enabled: boolean) => {
    setEnglishGapOnly(enabled);
    if (enabled) {
      // Drop selections that the filter is about to hide.
      const gapIds = new Set(englishGapGroupIds(stagedCourses));
      setSelectedIds((prev) => new Set([...prev].filter((id) => gapIds.has(id))));
    }
  };

  const progressLog = scrapeLogs.findLast((l) => l.event === "progress");

  const openSourceDialog = useCallback(async (course: StagedCourse) => {
    setSourceDialogCourse(course);
    setCourseSnaps([]);
    setCourseSnapsError(null);
    setPromptTexts({});
    setPromptTextsLoading({});
    if (!course.courseWebsite || !course.scrapeJobId) {
      setCourseSnapsError("No course URL or job ID available for this course.");
      return;
    }
    setCourseSnapsLoading(true);
    try {
      const params = new URLSearchParams({ job_id: course.scrapeJobId, course_url: course.courseWebsite });
      const res = await fetch(`/api/scrape/snapshot/for-course?${params}`);
      if (!res.ok) throw new Error(`Server returned ${res.status}`);
      const data = await res.json();
      setCourseSnaps(data.snapshots ?? []);
    } catch (e) {
      setCourseSnapsError(e instanceof Error ? e.message : "Failed to load snapshots.");
    } finally {
      setCourseSnapsLoading(false);
    }
  }, []);

  const loadSnapshotText = useCallback(async (snapId: number) => {
    setPromptTextsLoading(prev => ({ ...prev, [snapId]: true }));
    try {
      const res = await fetch(`/api/scrape/snapshot/text/${snapId}`);
      const text = await res.text();
      setPromptTexts(prev => ({ ...prev, [snapId]: res.ok ? text : `Error: ${text}` }));
    } catch (e) {
      setPromptTexts(prev => ({ ...prev, [snapId]: `Error: ${String(e)}` }));
    } finally {
      setPromptTextsLoading(prev => ({ ...prev, [snapId]: false }));
    }
  }, []);

  const runReplay = useCallback(async (jobId: string, courseUrl?: string) => {
    setReplayDialogOpen(true);
    setReplayTargetJobId(jobId);
    setReplayCourseUrl(courseUrl ?? null);
    setReplayResult(null);
    setReplayError(null);
    setReplayLogs([]);
    setReplayLoading(true);
    try {
      const params = new URLSearchParams();
      if (courseUrl) params.set("course_url", courseUrl);
      const qs = params.size > 0 ? `?${params}` : "";
      const res = await fetch(`/api/scrape/replay/${jobId}/stream${qs}`, {
        credentials: "include",
      });
      if (!res.ok) {
        const msg = await res.text().catch(() => String(res.status));
        throw new Error(`Server returned ${res.status}: ${msg}`);
      }
      const reader = res.body!.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const chunks = buf.split("\n\n");
        buf = chunks.pop() ?? "";
        for (const chunk of chunks) {
          const match = chunk.match(/^data: (.+)$/m);
          if (!match) continue;
          const data = JSON.parse(match[1]);
          if (data.event === "done") {
            setReplayResult(data.result);
            setReplayLoading(false);
            return;
          } else if (data.event === "error") {
            throw new Error(data.message);
          } else {
            setReplayLogs(prev => [...prev, data]);
          }
        }
      }
    } catch (e) {
      setReplayError(e instanceof Error ? e.message : "Replay failed.");
    } finally {
      setReplayLoading(false);
    }
  }, []);

  const commitReplay = useCallback(async () => {
    if (!replayTargetJobId) return;
    setReplayCommitting(true);
    setReplayError(null);
    try {
      const params = replayCourseUrl ? `?course_url=${encodeURIComponent(replayCourseUrl)}` : "";
      const res = await fetch(`/api/scrape/replay/${replayTargetJobId}/commit${params}`, { method: "POST" });
      if (!res.ok) {
        const msg = await res.text().catch(() => String(res.status));
        throw new Error(`Server returned ${res.status}: ${msg}`);
      }
      setReplayResult(await res.json());
    } catch (e) {
      setReplayError(e instanceof Error ? e.message : "Commit failed.");
    } finally {
      setReplayCommitting(false);
    }
  }, [replayTargetJobId, replayCourseUrl]);

  // Source-dialog helpers
  const closeSourceDialog = useCallback(() => {
    setSourceDialogCourse(null);
    setSdReplayLoading(false);
    setSdReplayResult(null);
    setSdReplayError(null);
    setSdReplayCommitting(false);
  }, []);

  const runInlineReplay = useCallback(async (course: StagedCourse) => {
    if (!course.courseWebsite || !course.scrapeJobId) return;
    setSdReplayResult(null);
    setSdReplayError(null);
    setSdReplayLoading(true);
    try {
      const params = `?course_url=${encodeURIComponent(course.courseWebsite)}`;
      const res = await fetch(`/api/scrape/replay/${course.scrapeJobId}${params}`, { method: "POST" });
      if (!res.ok) {
        const msg = await res.text().catch(() => String(res.status));
        throw new Error(`Server returned ${res.status}: ${msg}`);
      }
      setSdReplayResult(await res.json() as ReplayResult);
    } catch (e) {
      setSdReplayError(e instanceof Error ? e.message : "Replay failed.");
    } finally {
      setSdReplayLoading(false);
    }
  }, []);

  const commitInlineReplay = useCallback(async (course: StagedCourse) => {
    if (!course.courseWebsite || !course.scrapeJobId) return;
    setSdReplayCommitting(true);
    setSdReplayError(null);
    try {
      const params = `?course_url=${encodeURIComponent(course.courseWebsite)}`;
      const res = await fetch(`/api/scrape/replay/${course.scrapeJobId}/commit${params}`, { method: "POST" });
      if (!res.ok) {
        const msg = await res.text().catch(() => String(res.status));
        throw new Error(`Server returned ${res.status}: ${msg}`);
      }
      setSdReplayResult(await res.json() as ReplayResult);
    } catch (e) {
      setSdReplayError(e instanceof Error ? e.message : "Commit failed.");
    } finally {
      setSdReplayCommitting(false);
    }
  }, []);

  // Shared assistant panel: same conversation and unsaved-edit guards whether or not rows remain pending.
  const assistantPanel = reviewJobId ? (
    <div className="mb-3" data-testid="review-assistant-panel">
      {assistantRefreshDeferred && (
        <p role="status" className="mb-2 rounded border border-amber-200 bg-amber-50 px-2 py-1 text-xs text-amber-800" data-testid="status-assistant-refresh-deferred">
          Assistant changes are ready. The review list will refresh after you save or discard your open edits.
        </p>
      )}
      <ScrapePromptAssistant
        jobId={reviewJobId}
        onChanged={handleAssistantReviewChanged}
        onReviewJob={handleAssistantOpenReview}
        disabled={reviewRefreshing}
      />
      {bulkFixRefreshError && (
        <p role="status" className="mt-2 text-xs text-amber-800">{bulkFixRefreshError}</p>
      )}
    </div>
  ) : null;
  return (
    <div className="space-y-8">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold tracking-tight">Scraping & Import</h1>
          <p className="text-muted-foreground">Scrape university websites with AI or import from Excel files.</p>
        </div>
        <Can permission="bulk.import">
          <Link href="/bulk">
            <Button variant="outline">
              <FileSpreadsheet className="w-4 h-4 mr-2" />
              Upload Excel File
            </Button>
          </Link>
        </Can>
      </div>

      <ApplicationConfirmation selectedUni={selectedUni} onChanged={handleAssistantReviewChanged} />

      {/* ── Multi-Slot Scraper Panel ─────────────────────────────────────── */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <div className="w-8 h-8 bg-blue-500 rounded-lg flex items-center justify-center shrink-0">
              <Bot className="w-5 h-5 text-white" />
            </div>
            <div>
              <h2 className="text-base font-semibold text-gray-900">AI-Powered Web Scraper</h2>
              <p className="text-xs text-muted-foreground">Run up to 8 simultaneous scrapes. Each slot is independent.</p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Can permission="scraping.run">
              {slotIds.length < 8 && (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={addSlot}
                  className="h-8 text-blue-600 border-blue-200 hover:bg-blue-50"
                >
                  <PlusCircle className="w-3.5 h-3.5 mr-1.5" />
                  Add Slot
                </Button>
              )}
            </Can>
            <Can permission="scraping.cancel">
              <Button
                variant="outline"
                size="sm"
                onClick={forceCancelAll}
                className="h-8 border-red-200 text-red-600 hover:bg-red-50"
                title="Force cancel all running scrapes"
              >
                <StopCircle className="w-3.5 h-3.5 mr-1.5" />
                Cancel All
              </Button>
            </Can>
          </div>
        </div>

        <div className={`grid gap-4 ${slotIds.length === 1 ? "grid-cols-1 max-w-2xl" : "grid-cols-1 sm:grid-cols-2"}`}>
          {slotIds.map((id, index) => (
            <ScrapeJobCard
              key={id}
              slotId={id}
              slotIndex={index}
              universities={uniData?.data || []}
              currentReview={reviewJobId ? { jobId: reviewJobId, count: stagedCourses.length, runCount: reviewRunBreakdown.length || undefined } : undefined}
              onReviewReady={handleReviewReady}
              onReportStarted={() => void fetchHistory()}
              onRemove={() => removeSlot(id)}
              canRemove={slotIds.length > 1}
              forceResetKey={forceResetKey}
              initialJobId={slotServerJobs[id]?.jobId}
              initialStartedAt={slotServerJobs[id]?.startedAt}
              initialStatus={slotServerJobs[id]?.status}
            />
          ))}
        </div>
      </div>

      <ApprovedQualificationCohorts universities={uniData?.data || []}
        onApplied={(jobId) => loadStagedCourses(jobId, false)} />

      {showReview && stagedCourses.length === 0 && lastScrapeInfo?.staged === 0 && selectedUni && selectedUni !== ALL && (
        <Card className="border border-amber-200 bg-amber-50">
          <CardContent className="py-4 space-y-3">
            <div className="flex items-center justify-between gap-4">
              <div className="flex items-start gap-2">
                <AlertTriangle className="w-5 h-5 text-amber-600 mt-0.5 shrink-0" />
                <div>
                  <p className="text-sm font-medium text-amber-900">No pending courses — scrape returned 0 results</p>
                  <p className="text-xs text-amber-700 mt-0.5">
                    Previously rejected courses block re-staging for 30 days. Click <strong>Clear rejected</strong> to remove that block, then scrape again.
                  </p>
                </div>
              </div>
              <Button
                size="sm"
                variant="outline"
                className="text-purple-600 border-purple-200 hover:bg-purple-50 shrink-0"
                onClick={handleClearRejected}
                disabled={clearingRejected}
              >
                {clearingRejected ? <Loader2 className="w-3 h-3 mr-1 animate-spin" /> : <XCircle className="w-3 h-3 mr-1" />}
                Clear rejected
              </Button>
            </div>
            {runCoverageReport && <RunCoverageSummary report={runCoverageReport} />}
          </CardContent>
        </Card>
      )}

      {showReview && removalReconciliation?.ready && (
        <Card className="border-2 border-amber-200">
          <CardHeader className="pb-3">
            <CardTitle className="flex flex-wrap items-center gap-2 text-lg">
              <ShieldCheck className="w-5 h-5 text-amber-600" />
              Reconcile courses missing from this scrape
              <Badge className="bg-amber-100 text-amber-800">
                {removalReconciliation.courses.filter((course) => course.decision === null).length} to review
              </Badge>
            </CardTitle>
            <p className="text-sm text-muted-foreground">
              These active live courses were not linked to an approved row from this scrape. Check each course before marking it inactive.
              Nothing is deleted, and a later approval can reactivate it.
            </p>
            {removalReconciliation.warning && (
              <div className="text-xs text-amber-800 bg-amber-50 border border-amber-200 rounded-md p-2">
                {removalReconciliation.warning}
              </div>
            )}
            {(removalReconciliation.rejectedOrUnlinkedCount > 0 || removalReconciliation.duplicateLinkedCourseIds.length > 0) && (
              <div className="text-xs text-gray-600">
                Safety checks: {removalReconciliation.rejectedOrUnlinkedCount} rejected or unlinked staged row(s) were not treated as proof of presence
                {removalReconciliation.duplicateLinkedCourseIds.length > 0
                  ? `; ${removalReconciliation.duplicateLinkedCourseIds.length} duplicate linked course ID(s) were collapsed.`
                  : "."}
              </div>
            )}
          </CardHeader>
          <CardContent>
            {removalReconciliation.courses.length === 0 ? (
              <p className="text-sm text-green-700">No active live courses are missing from this reviewed scrape.</p>
            ) : (
              <div className="border rounded-lg divide-y">
                {removalReconciliation.courses.map((course) => (
                  <div key={course.courseId} className="p-3 flex flex-wrap items-center justify-between gap-3">
                    <div className="min-w-0">
                      <div className="flex items-center gap-2">
                        <span className="font-medium text-sm">{course.courseName}</span>
                        {course.courseWebsite && (
                          <a href={course.courseWebsite} target="_blank" rel="noopener noreferrer" className="text-blue-500" title="Open live course page">
                            <ExternalLink className="w-3.5 h-3.5" />
                          </a>
                        )}
                      </div>
                      {course.decision && (
                        <p className="text-xs text-gray-500 mt-1">
                          {course.decision === "remove" ? "Marked inactive" : "Kept active"}
                          {course.decidedBy ? ` by ${course.decidedBy}` : ""}
                          {course.decidedAt ? ` on ${new Date(course.decidedAt).toLocaleString()}` : ""}
                        </p>
                      )}
                    </div>
                    {course.decision === null ? (
                      <Can permission="staged.approve">
                        <div className="flex gap-2">
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={removalDecisionId === course.courseId}
                            onClick={() => void handleRemovalDecision(course.courseId, "keep")}
                          >
                            Keep active
                          </Button>
                          <Button
                            size="sm"
                            variant="outline"
                            className="text-red-600 border-red-200 hover:bg-red-50"
                            disabled={removalDecisionId === course.courseId}
                            onClick={() => void handleRemovalDecision(course.courseId, "remove")}
                          >
                            {removalDecisionId === course.courseId && <Loader2 className="w-3.5 h-3.5 mr-1 animate-spin" />}
                            Mark inactive
                          </Button>
                        </div>
                      </Can>
                    ) : (
                      <Badge variant="outline" className={course.decision === "remove" ? "text-red-700" : "text-green-700"}>
                        {course.decision === "remove" ? "Inactive" : "Active"}
                      </Badge>
                    )}
                  </div>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      )}

      {showReview && removalReconciliation && !removalReconciliation.ready && stagedCourses.length === 0 && (
        <Card className="border border-gray-200 bg-gray-50">
          <CardContent className="py-4 flex items-start gap-2">
            <Info className="w-5 h-5 text-gray-500 mt-0.5 shrink-0" />
            <div>
              <p className="text-sm font-medium text-gray-800">Removal reconciliation is not available for this run</p>
              <p className="text-xs text-gray-600 mt-1">{removalReconciliation.blockedReason}</p>
            </div>
          </CardContent>
        </Card>
      )}

      {bulkFixJob && !showReview && (
        <Card className={["queued", "running"].includes(bulkFixJob.status) ? "border-blue-200 bg-blue-50" : "border-green-200 bg-green-50"}>
          <CardContent className="p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 font-medium">
                {["queued", "running"].includes(bulkFixJob.status)
                  ? <Loader2 className="h-4 w-4 animate-spin text-blue-600" />
                  : <CheckCircle2 className="h-4 w-4 text-green-600" />}
                Background Fix {bulkFixJob.status.replaceAll("_", " ")}
              </div>
              <span className="text-sm">{bulkFixJob.processed}/{bulkFixJob.total} processed</span>
            </div>
            <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-sm">
              <span>{bulkFixJob.queued} queued</span>
              <span>{bulkFixJob.running} running</span>
              <FixFieldCounts results={bulkFixJob.results} requested={bulkFixJob.targetFields} />
              <span>{bulkFixJob.completed} {bulkFixJob.smart ? "with detected issues resolved" : "completed"}</span>
              {bulkFixJob.smart && <span>{bulkFixJob.notAttempted ?? 0} not attempted · {bulkFixJob.skipped ?? 0} skipped · {bulkFixJob.alreadyResolved ?? 0} already resolved</span>}
              <span className="text-red-700">{bulkFixJob.failed} failed</span>
              {(bulkFixJob.sourceUnchecked ?? 0) > 0 && <span>{bulkFixJob.sourceUnchecked} not checked (time limit, values unchanged)</span>}
            </div>
            <p className="mt-2 text-xs text-muted-foreground">
              This status was restored from the durable repair job. Open the related course review to inspect repaired fields.
            </p>
            {isCompletedFixStatus(bulkFixJob.status) && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="mt-3"
                onClick={() => void openCompletedFixResults(bulkFixJob)}
              >
                View Fix results
              </Button>
            )}
          </CardContent>
        </Card>
      )}

      {campusProgress && stagedCourses.length === 0 && <p role="status" className="p-3 text-blue-700">
        Loading courses for review…
      </p>}
      {requirementReportJobId && requirementRecoveryRequest > 0 && (
        <CourseReport
          jobId={requirementReportJobId}
          openRequest={requirementRecoveryRequest}
          prefillCourses={requirementRecoveryCourses}
          onReview={(id) => handleReviewReady(id, selectedUniversityName || "University", true)}
          onStarted={() => void fetchHistory()}
        />
      )}
      {showReview && stagedCourses.length > 0 && (() => {
        const logicalGroups = groupLegacyCampusRows(stagedCourses);
        const qualityBlockedCount = stagedCourses.filter(
          course => course.autoPublishStatus === "data_quality_failure",
        ).length;
        const englishGapGroups = logicalGroups.filter(group =>
          group.members.some(member => parseEnglishSourceGap(member.scrapeWarnings)));
        const filteredGroups = englishGapOnly ? englishGapGroups : logicalGroups;
        const displayedGroups = qualitySortDesc
          ? [...filteredGroups].sort((a, b) => {
              const qa = courseQualityMap[a.course.id]?.score ?? 100;
              const qb = courseQualityMap[b.course.id]?.score ?? 100;
              return qa - qb; // ascending = worst first
            })
          : filteredGroups;
        const retryRows = displayedGroups.flatMap(group => group.members)
          .filter(course => rowApprovalFailures(course, approvalFailures)
            .some(failure => failure.reasonCode === "official_source_unavailable"));

        // Root causes: aggregate issue labels across all scored courses
        // University quality includes other jobs/statuses. Review summaries
        // must describe only the persisted rows actually displayed here.
        const qualityEntries = stagedCourses.flatMap(course =>
          courseQualityMap[course.id] ? [courseQualityMap[course.id]] : []);
        const causeCounts: Record<string, { count: number; severity: string }> = {};
        for (const qd of qualityEntries) {
          for (const issue of qd.issues) {
            if (!causeCounts[issue.label]) causeCounts[issue.label] = { count: 0, severity: issue.severity };
            causeCounts[issue.label].count++;
          }
        }
        const topCauses = Object.entries(causeCounts)
          .sort(([, a], [, b]) => b.count - a.count)
          .slice(0, 6);
        const blockedCount = qualityEntries.filter(q => q.score < 60).length;
        const needsReviewCount = qualityEntries.filter(q => q.score >= 60 && q.score < 85).length;
        const goodCount = qualityEntries.filter(q => q.score >= 85).length;

        return (
        <Card className="border-2 border-green-100">
          {campusProgress && <div role="status" className="p-3 text-blue-700">Loading courses for review…</div>}
          {latestAvailableJobId && latestAvailableJobId !== reviewJobId && (
            <div className="flex items-center justify-between gap-3 px-4 py-2 bg-blue-50 border-b border-blue-200 rounded-t-lg">
              <span className="text-xs font-medium text-blue-800">
                ✦ New scrape results available
              </span>
              <Button
                size="sm"
                variant="outline"
                className="h-6 text-xs text-blue-700 border-blue-300 hover:bg-blue-100 px-2"
                onClick={() => loadStagedCourses(latestAvailableJobId)}
              >
                Load latest results
              </Button>
            </div>
          )}
          <CardHeader className="pb-3">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <CardTitle className="flex items-center gap-2 text-lg">
                  <Eye className="w-5 h-5 text-green-600" />
                  Review Scraped Courses
                  <Badge className="bg-blue-100 text-blue-700" data-testid="text-review-logical-course-count">
                    {logicalGroups.length} course groups
                  </Badge>
                  <Badge variant="outline" data-testid="text-review-entry-count">
                    {stagedCourses.length} pending entries in this review
                  </Badge>
                  {qualityBlockedCount > 0 && (
                    <Badge variant="outline" className="border-red-300 bg-red-50 text-red-800" data-testid="text-review-quality-blocked-count">
                      {qualityBlockedCount} need data-quality fixes
                    </Badge>
                  )}
                  <span className="text-xs text-muted-foreground">Campus-specific rows stay separate for approval and evidence.</span>
                  {selectedUniversityName && (
                    <Badge
                      variant="outline"
                      className="max-w-[280px] truncate border-green-200 bg-green-50 text-green-800 font-medium"
                      title={`University: ${selectedUniversityName}`}
                    >
                      <Globe className="w-3 h-3 mr-1 shrink-0" />
                      <span className="truncate">{selectedUniversityName}</span>
                    </Badge>
                  )}
                </CardTitle>
                <div className="mt-2 space-y-2">
                  <CurrentReviewSummary pendingCount={stagedCourses.length}
                    originallyStaged={lastScrapeInfo?.staged} refreshedAt={reviewReloadedAt}
                    runCount={reviewRunBreakdown.length || undefined} />
                  <ReviewRunBreakdown runs={reviewRunBreakdown} />
                  <RunCoverageSummary report={runCoverageReport} />
                </div>
                {lastScrapeInfo && (
                  <details className="text-xs text-gray-500 mt-2" data-testid="original-scrape-history">
                    <summary className="cursor-pointer">Original scrape history — not current review totals</summary>
                  <p className="mt-1">
                    Original scrape: <span className="font-medium text-gray-700">
                      {lastScrapeInfo.staged} review entries staged in{" "}
                      {lastScrapeInfo.durationMs != null
                        ? lastScrapeInfo.durationMs >= 3600000
                          ? `${Math.floor(lastScrapeInfo.durationMs / 3600000)}h ${Math.floor((lastScrapeInfo.durationMs % 3600000) / 60000)}m`
                          : `${Math.floor(lastScrapeInfo.durationMs / 60000)}m ${Math.floor((lastScrapeInfo.durationMs % 60000) / 1000)}s`
                        : "–"}
                    </span>
                    {lastScrapeInfo.startedAt && (
                      <> &bull; Started {new Date(lastScrapeInfo.startedAt).toISOString().replace("T", " ").slice(0, 16)} UTC</>
                    )}
                    {(lastScrapeInfo.skipped > 0 || lastScrapeInfo.errors > 0) && (
                      <> &bull; {lastScrapeInfo.skipped} skipped{lastScrapeInfo.errors > 0 ? `, ${lastScrapeInfo.errors} errors` : ""}</>
                    )}
                    {lastScrapeInfo.staged > lastScrapeInfo.totalFound && (
                      <> &bull; {lastScrapeInfo.totalFound} source courses expanded into campus-specific entries; these are not {lastScrapeInfo.staged} distinct courses</>
                    )}
                  </p>
                  </details>
                )}
                {qualityBlockedCount > 0 && (
                  <p className="mt-2 text-xs text-red-800" role="status" data-testid="text-review-quality-warning">
                    All {stagedCourses.length} pending entries are included below, including {qualityBlockedCount} with data-quality failures.
                    {" "}These records remain pending for correction. Approval and publication checks still apply.
                  </p>
                )}
              </div>
              <div className="flex flex-wrap gap-2 shrink-0">
                {reviewJobId && (
                  <Button
                    size="sm"
                    variant="outline"
                    className="text-gray-600 border-gray-200 hover:bg-gray-50"
                    onClick={handleRefreshReview}
                    disabled={reviewRefreshing}
                    title="Reload staged courses and refresh quality scores"
                  >
                    {reviewRefreshing ? (
                      <Loader2 className="w-3 h-3 mr-1 animate-spin" />
                    ) : (
                      <RefreshCw className="w-3 h-3 mr-1" />
                    )}
                    {reviewRefreshing ? "Refreshing…" : "Refresh"}
                  </Button>
                )}
                {selectedUni && selectedUni !== ALL && (
                  <Button
                    size="sm"
                    variant="outline"
                    className="text-teal-600 border-teal-200 hover:bg-teal-50"
                    onClick={handleCleanCourseNames}
                    disabled={cleaningNames}
                    title="Strip university-name suffixes from course names"
                  >
                    {cleaningNames ? <Loader2 className="w-3 h-3 mr-1 animate-spin" /> : null}
                    Clean names
                  </Button>
                )}
                {selectedUni && selectedUni !== ALL && (
                  <Button
                    size="sm"
                    variant="outline"
                    className="text-orange-600 border-orange-200 hover:bg-orange-50"
                    onClick={handleDedupPending}
                    title="Remove duplicate courses — keeps the newest copy of each course name"
                  >
                    Dedup
                  </Button>
                )}
                {selectedUni && selectedUni !== ALL && (
                  <Button
                    size="sm"
                    variant="outline"
                    className="text-purple-600 border-purple-200 hover:bg-purple-50"
                    onClick={handleClearRejected}
                    disabled={clearingRejected}
                    title="Delete all rejected staged courses so they can be re-staged on the next scrape"
                  >
                    {clearingRejected ? <Loader2 className="w-3 h-3 mr-1 animate-spin" /> : <XCircle className="w-3 h-3 mr-1" />}
                    Clear rejected
                  </Button>
                )}
                {selectedUni && selectedUni !== ALL && stagedCourses.length > 0 && (
                  <Button
                    size="sm"
                    variant="outline"
                    className="text-red-600 border-red-200 hover:bg-red-50"
                    onClick={() => setShowBulkRejectDialog(true)}
                    disabled={bulkRejecting}
                    title="Reject all pending courses at once so a fresh scrape can replace them"
                  >
                    {bulkRejecting ? <Loader2 className="w-3 h-3 mr-1 animate-spin" /> : <XCircle className="w-3 h-3 mr-1" />}
                    Reject all ({stagedCourses.length})
                  </Button>
                )}
                <Button
                  size="sm"
                  variant="outline"
                  className={`border-blue-200 ${stagedCourses.length === 0 ? "text-gray-400 hover:bg-gray-50 cursor-not-allowed" : "text-blue-600 hover:bg-blue-50"}`}
                  onClick={stagedCourses.length === 0 ? undefined : handleFixSelected}
                  disabled={selectedIds.size === 0 || fixingSelected || analyzingFix || approving}
                  title={stagedCourses.length === 0
                    ? "Fix Selected is unavailable — no staged courses yet."
                    : "Analyse selected courses for missing fields, then re-run AI extraction"
                  }
                >
                  {(fixingSelected || analyzingFix) ? <Loader2 className="w-4 h-4 mr-1 animate-spin" /> : <Sparkles className="w-4 h-4 mr-1" />}
                  Smart Fix ({selectedIds.size})
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  className="text-red-600 border-red-200 hover:bg-red-50"
                  onClick={handleRejectSelected}
                  disabled={selectedIds.size === 0 || approving}
                >
                  <XCircle className="w-4 h-4 mr-1" />
                  Reject ({selectedIds.size})
                </Button>
                <Button
                  size="sm"
                  className="bg-green-600 hover:bg-green-700 text-white"
                  onClick={() => handleApproveSelected()}
                  disabled={
                    selectedIds.size === 0
                    || approving
                    || campusProgress !== null
                    || (accuracyGate !== null && !accuracyGate.canApprove)
                    || !logicalGroups.some(group => group.ids.some(id => selectedIds.has(id)) && !group.members.some(isPartTimeOnlyCourse))
                  }
                  title={
                    accuracyGate !== null && !accuracyGate.canApprove
                      ? `Accuracy Gate FAIL (${accuracyGate.summary?.unresolvedCount ?? 0} unresolved exception(s)) — pass audit or accept each exception first`
                      : "Submit selected courses for approval; review location-specific fee evidence before publishing"
                  }
                >
                  {approving ? <Loader2 className="w-4 h-4 mr-1 animate-spin" /> : <CheckCircle2 className="w-4 h-4 mr-1" />}
                  {approving && approveProgress
                    ? `Approving ${approveProgress.done}/${approveProgress.total}…`
                    : (() => {
                        const count = logicalGroups.filter(group => group.ids.some(id => selectedIds.has(id))).length;
                        return `Approve (${count} course${count === 1 ? "" : "s"})`;
                      })()}
                </Button>
              </div>
            </div>
            <AccuracyGatePanel
              universityId={stagedCourses[0]?.universityId ?? null}
              onGateChange={setAccuracyGate}
            />
            <p className="text-sm text-muted-foreground">
              Tick courses, then use <strong>Fix</strong> once to recover all detected missing requirements, <strong>Approve</strong> to publish, or <strong>Reject</strong> to discard.
            </p>
            <p className="text-sm text-muted-foreground" role="status">
              One course can include multiple locations and their fee evidence. Review location-specific fees before approval; unresolved fees remain pending.
            </p>
            {logicalGroups.some(group => group.ids.some(id => selectedIds.has(id)) && group.members.some(isPartTimeOnlyCourse)) && (
              <p className="text-sm text-amber-800" role="status">{PART_TIME_APPROVAL_REASON} Selected groups containing a part-time-only campus will be skipped and left pending.</p>
            )}
          </CardHeader>
          <CardContent>
            {retryRows.length > 0 && (
              <Can permission="staged.approve">
                <section aria-label="Temporary approval failures" className="mb-3 rounded-lg border border-amber-300 p-3 text-sm">
                  <p>Retry only these temporary official-source failures. Each row will be checked again against the official source using normal approval. Other selected rows will not be submitted.</p>
                  <ul className="my-2 list-inside list-disc">
                    {retryRows.map(course => (
                      <li key={course.id}>{course.courseName} — {course.courseLocation || "Location not specified"} (row {course.id})</li>
                    ))}
                  </ul>
                  <Button type="button" variant="outline" size="sm"
                    disabled={approving || campusProgress !== null || reviewRefreshing}
                    onClick={() => void handleApproveSelected(retryRows.map(course => course.id))}>
                    Retry temporary failures ({retryRows.length})
                  </Button>
                  <p className="mt-2 text-xs text-muted-foreground">One attempt per click. Any rows that still fail remain pending for review; there is no automatic retry.</p>
                </section>
              </Can>
            )}
            {assistantPanel}
            <DatedCatalogueReview courses={stagedCourses} />
            {bulkFixJob && (
              <div className={`mb-3 rounded-lg border p-3 ${
                ["queued", "running"].includes(bulkFixJob.status)
                  ? "border-blue-200 bg-blue-50"
                  : bulkFixJob.failed > 0 || bulkFixJob.noProgress > 0 || (bulkFixJob.sourceUnchecked ?? 0) > 0
                    ? "border-orange-200 bg-orange-50"
                    : "border-slate-200 bg-slate-50"
              }`}>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2 text-sm font-medium">
                    {["queued", "running"].includes(bulkFixJob.status)
                      ? <Loader2 className="h-4 w-4 animate-spin text-blue-600" />
                      : bulkFixJob.failed > 0 || bulkFixJob.noProgress > 0 || (bulkFixJob.sourceUnchecked ?? 0) > 0
                        ? <AlertTriangle className="h-4 w-4 text-orange-600" />
                        : <Info className="h-4 w-4 text-slate-600" />}
                    {["queued", "running"].includes(bulkFixJob.status)
                      ? `Background Fix ${bulkFixJob.status.replaceAll("_", " ")}`
                      : "Background Fix finished — review results"}
                  </div>
                  <span className="text-xs text-muted-foreground">{bulkFixJob.processed}/{bulkFixJob.total} processed</span>
                </div>
                <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs">
                  <span>{bulkFixJob.queued} queued</span>
                  <span>{bulkFixJob.running} running</span>
                  <FixFieldCounts results={bulkFixJob.results} requested={bulkFixJob.targetFields} />
                  <span>{bulkFixJob.completed} {bulkFixJob.smart ? "with detected issues resolved" : "reported complete by issue checks"}</span>
                  {bulkFixJob.smart && <span>{bulkFixJob.notAttempted ?? 0} not attempted · {bulkFixJob.skipped ?? 0} skipped · {bulkFixJob.alreadyResolved ?? 0} already resolved</span>}
                  <span className="text-red-700">{bulkFixJob.failed} failed</span>
                  {(bulkFixJob.sourceUnchecked ?? 0) > 0 && <span>{bulkFixJob.sourceUnchecked} not checked (time limit, values unchanged)</span>}
                </div>
                {bulkFixJob.errorMessage && (
                  <p className="mt-2 text-xs text-red-700">{bulkFixJob.errorMessage}</p>
                )}
                {["queued", "running"].includes(bulkFixJob.status) && (
                  <p className="mt-2 text-xs text-blue-700">This job continues if you close or reload the page.</p>
                )}
                {isCompletedFixStatus(bulkFixJob.status) && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="mt-3"
                    onClick={() => void openCompletedFixResults(bulkFixJob)}
                  >
                    View Fix results
                  </Button>
                )}
              </div>
            )}
            {/* Quality summary + root causes bar */}
            {qualityEntries.length > 0 && (
              <div className="mb-3 rounded-lg border border-gray-200 bg-gray-50 p-3 flex flex-wrap gap-4 items-start">
                {/* Tier counts */}
                <div className="flex gap-3 items-center shrink-0">
                  <div className="flex items-center gap-1.5">
                    <span className="w-2.5 h-2.5 rounded-full bg-green-500 inline-block" />
                    <span className="text-xs text-gray-700 font-medium">Good: <strong>{goodCount}</strong></span>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <span className="w-2.5 h-2.5 rounded-full bg-yellow-400 inline-block" />
                    <span className="text-xs text-gray-700 font-medium">Review: <strong>{needsReviewCount}</strong></span>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <span className="w-2.5 h-2.5 rounded-full bg-red-500 inline-block" />
                    <span className="text-xs text-gray-700 font-medium">Blocked: <strong>{blockedCount}</strong></span>
                  </div>
                </div>
                {/* Top root causes */}
                {topCauses.length > 0 && (
                  <div className="flex flex-wrap gap-1.5 items-center">
                    <span className="text-[10px] font-semibold text-gray-500 uppercase tracking-wide shrink-0">Top issues:</span>
                    {topCauses.map(([label, { count, severity }]) => (
                      <span
                        key={label}
                        className={`inline-flex items-center gap-1 text-[10px] font-medium rounded px-2 py-0.5 ${
                          severity === "critical" ? "bg-red-100 text-red-800" :
                          severity === "warning"  ? "bg-yellow-100 text-yellow-800" :
                          "bg-gray-100 text-gray-600"
                        }`}
                      >
                        <span className="font-bold">{count}</span> {label}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            )}
            {(englishGapGroups.length > 0 || englishGapOnly) && (
              <div className="mb-2 flex flex-wrap items-center gap-2 rounded border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-900"
                data-testid="english-source-gap-filter">
                <label className="inline-flex items-center gap-2 font-medium">
                  <input type="checkbox" className="rounded border-gray-300" checked={englishGapOnly}
                    data-testid="toggle-english-source-gap-filter"
                    onChange={(event) => changeEnglishGapFilter(event.target.checked)} />
                  Show only courses whose English could not be verified from an official source ({englishGapGroups.length})
                </label>
                <span className="text-amber-800">Each row shows the reason and the official page checked; enter values yourself or request a recheck with an official URL.</span>
              </div>
            )}
            <div className="border rounded-lg overflow-hidden">
              <div className="overflow-x-auto">
                <table className="w-full text-sm">
                  <thead className="bg-gray-50 border-b">
                    <tr>
                      <th className="p-2 w-10">
                        <input
                          type="checkbox"
                          checked={visibleCourseIds(stagedCourses).length > 0
                            && visibleCourseIds(stagedCourses).every((id) => selectedIds.has(id))
                            && selectedIds.size === visibleCourseIds(stagedCourses).length}
                          onChange={toggleAll}
                          data-testid="checkbox-select-all-staged"
                          className="rounded border-gray-300"
                        />
                      </th>
                      <th className="text-left p-2 font-medium text-gray-600 min-w-[200px]">Course Name</th>
                      <th className="text-center p-2 font-medium text-gray-600 w-16">Score</th>
                      <th
                        className="text-center p-2 font-medium text-indigo-600 w-[116px] cursor-pointer select-none hover:bg-gray-100 whitespace-nowrap"
                        onClick={() => setQualitySortDesc((d) => !d)}
                        title="Sort by worst quality first"
                      >
                        Data Quality {qualitySortDesc ? "↑ worst" : "↓"}
                      </th>
                      <th className="text-left p-2 font-medium text-gray-600">Level</th>
                      <th className="text-left p-2 font-medium text-gray-600">Duration</th>
                      <th className="text-right p-2 font-medium text-gray-600">Intl. Fee</th>
                      <th className="text-center p-2 font-medium text-purple-600">IELTS</th>
                      <th className="text-center p-2 font-medium text-orange-600">PTE</th>
                      <th className="text-center p-2 font-medium text-rose-600">TOEFL</th>
                      <th className="text-center p-2 font-medium text-teal-600">CAE</th>
                      <th className="text-center p-2 font-medium text-emerald-600">DET</th>
                      <th className="text-left p-2 font-medium text-gray-600">Intakes</th>
                      <th className="text-left p-2 font-medium text-gray-600">Course Location</th>
                      <th className="text-left p-2 font-medium text-gray-600">Mode</th>
                      <th className="text-center p-2 font-medium text-gray-600 w-[120px]">Actions</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y">
                    {displayedGroups.map(({ course: sourceCourse, members, ids }) => {
                      const locations = [...new Set(members.map(member => member.courseLocation?.trim()).filter((value): value is string => Boolean(value)))];
                      const course = locations.length > 1 ? { ...sourceCourse, courseLocation: locations.join(", ") } : sourceCourse;
                      const qData = courseQualityMap[course.id];
                      const qExpanded = qualityExpanded.has(course.id);
                      const groupSelected = ids.every(id => selectedIds.has(id));
                      const selectedFeeLines = legacyCampusReviewFees(members);
                      const groupName = legacyCampusGroupName(members);
                      const groupPublishStatus = members.some(member => member.autoPublishStatus === "data_quality_failure")
                        ? "data_quality_failure" : course.autoPublishStatus;
                      return (<Fragment key={course.id}>
                      <tr className={`hover:bg-gray-50 ${groupSelected ? "bg-blue-50/50" : ""}`} data-testid={`row-logical-course-${course.id}`}>
                        <td className="p-2">
                          <input
                            type="checkbox"
                            checked={groupSelected}
                            onChange={() => ids.forEach(toggleSelect)}
                            className="rounded border-gray-300"
                            data-testid={`checkbox-logical-course-${course.id}`}
                          />
                        </td>
                        <td className="p-2">
                          <div className="flex items-start gap-1 min-w-[280px] max-w-[420px]">
                            <span className="font-medium text-gray-800 break-words" title={groupName ?? course.courseName}>
                              {groupName ?? course.courseName}
                            </span>
                            {course.courseWebsite && (
                              <a
                                href={course.courseWebsite}
                                target="_blank"
                                rel="noopener noreferrer"
                                title={`Verify: ${course.courseWebsite}`}
                                className="flex-shrink-0 text-blue-400 hover:text-blue-600 transition-colors mt-1"
                                onClick={(e) => e.stopPropagation()}
                              >
                                <ExternalLink className="w-3.5 h-3.5" />
                              </a>
                            )}
                          </div>
                          {course.category && (
                            <div className="text-xs text-gray-400 break-words">{course.category}</div>
                          )}
                          <div className="flex flex-wrap gap-1 mt-1">
                            {groupPublishStatus && (
                              <Badge variant="outline" title="Auto-publish decision" className={`text-[10px] ${
                                groupPublishStatus === "approved" ? "text-green-700 border-green-200" :
                                groupPublishStatus === "rejected" ? "text-red-700 border-red-200" :
                                groupPublishStatus === "data_quality_failure" ? "text-red-800 border-red-400 bg-red-50 font-semibold" :
                                "text-amber-700 border-amber-200"
                              }`}>
                                {groupPublishStatus === "data_quality_failure"
                                  ? "⛔ Data Quality Failure"
                                  : `Publish: ${groupPublishStatus === "approved" ? "ready" : groupPublishStatus === "pending_review" ? "review" : groupPublishStatus}`}
                              </Badge>
                            )}
                            {course.eligibilityStatus && (
                              <Badge variant="outline" title="Eligibility for international on-campus students" className={`text-[10px] ${
                                course.eligibilityStatus === "eligible" ? "text-green-700 border-green-200" :
                                course.eligibilityStatus === "rejected" ? "text-red-700 border-red-200" :
                                "text-amber-700 border-amber-200"
                              }`}>
                                Eligibility: {course.eligibilityStatus}
                              </Badge>
                            )}
                            {(() => {
                              const tbcSet = new Set<string>(
                                members.flatMap((m) => [
                                  ...(m.tbcFields ?? []),
                                  ...(m.internationalFee == null && (m.feeTerm || "").toLowerCase() === "tbc by university" ? ["fee"] : []),
                                ])
                              );
                              if (tbcSet.size === 0) return null;
                              const labels: Record<string, string> = {
                                fee: "Fee TBC",
                                intake: "Intake TBC",
                                duration: "Duration TBC",
                                campus: "Campus TBC",
                                english: "English TBC",
                              };
                              return Array.from(tbcSet).map((field) => (
                                <Badge
                                  key={`tbc-${field}`}
                                  variant="outline"
                                  title="TBC by university — checked course page and central university pages; non-blocking"
                                  className="text-[10px] bg-amber-50 text-amber-800 border-amber-300"
                                >
                                  {labels[field] ?? `${field} TBC`}
                                </Badge>
                              ));
                            })()}
                            {otherScrapeWarnings(course.scrapeWarnings).length > 0 && (
                              <span
                                className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-amber-50 border border-amber-300 text-amber-700 text-[10px] font-medium cursor-help"
                                title={otherScrapeWarnings(course.scrapeWarnings).join("\n")}
                              >
                                <AlertTriangle className="w-3 h-3 flex-shrink-0" />
                                {otherScrapeWarnings(course.scrapeWarnings).length === 1 ? "1 scrape warning" : `${otherScrapeWarnings(course.scrapeWarnings).length} scrape warnings`}
                              </span>
                            )}
                          </div>
                          {members.map(member => {
                            const gap = parseEnglishSourceGap(member.scrapeWarnings);
                            return gap ? (
                              <EnglishSourceGapNotice key={member.id} gap={gap} courseId={member.id}
                                onEdit={() => void openEditCourse(member)}
                                onReport={reviewJobId ? () => reportEnglishSourceGap(member, gap) : undefined} />
                            ) : null;
                          })}
                          <QualificationRefresh courseId={course.id} metadata={course.extractionMethod ?? course.extraction_method}
                            onApplied={() => reviewJobId ? loadStagedCourses(reviewJobId) : Promise.resolve()} />
                          {members.flatMap(member => rowApprovalFailures(member, approvalFailures)).map(failure => (
                            <div key={failure.id} role="alert" className="mt-2 rounded border border-amber-300 p-2 text-xs" data-testid={`approval-failure-${failure.id}`}>
                              {ids.length > 1 && <p>Row {failure.id}: {members.find(member => member.id === failure.id)?.courseLocation}</p>}
                              <p>{failure.error}</p>
                              {failure.attemptedAt && <p>Last approval attempt: <time dateTime={failure.attemptedAt}>{new Date(failure.attemptedAt).toLocaleString()}</time></p>}
                              {failure.reasonCode === "changed_cohort" && !((course.extractionMethod ?? course.extraction_method) && typeof (course.extractionMethod ?? course.extraction_method) === "object" && "ulaw_qualification_scope" in ((course.extractionMethod ?? course.extraction_method) as object)) && (
                                <p>This joint parent has not been split. Re-extract current official evidence and review the qualification split; cohort preview is available only for split awards.</p>
                              )}
                              <Can permission="staged.approve">
                                {failure.reasonCode && failure.reasonCode !== "official_source_unavailable" && (
                                  <Button type="button" variant="outline" size="sm" data-testid={`review-approval-evidence-${failure.id}`}
                                    onClick={() => handleOpenReview(failure.id)}>Review staged evidence</Button>
                                )}
                                {(!failure.reasonCode || failure.reasonCode === "official_source_unavailable") && (
                                  <Button type="button" variant="outline" size="sm" disabled={approving} data-testid={`retry-approval-${failure.id}`}
                                    onClick={() => handleApproveSelected([failure.id])}>Retry approval</Button>
                                )}
                              </Can>
                            </div>
                          ))}
                          {course.notes && (
                            <div className="text-xs text-amber-600 truncate mt-0.5" title={course.notes}>⚠ {course.notes}</div>
                          )}
                          {course.requirementStatus && (
                            <div className="mt-1.5 space-y-1 text-xs" data-testid={`requirement-status-${course.id}`}>
                              {course.requirementStatus.academic.state === "qualification_based" ? (
                                <div className="rounded border border-emerald-200 bg-emerald-50 p-1.5 text-emerald-900">
                                  <span className="font-semibold">Verified qualification requirement</span>
                                  {course.requirementStatus.academic.requirementText && (
                                    <span> — {course.requirementStatus.academic.requirementText}</span>
                                  )}
                                  {course.requirementStatus.academic.sourceUrl && (
                                    <a
                                      href={course.requirementStatus.academic.sourceUrl}
                                      target="_blank"
                                      rel="noreferrer"
                                      className="ml-1 font-medium underline"
                                    >
                                      Official requirement source
                                    </a>
                                  )}
                                </div>
                              ) : course.requirementStatus.academic.state === "numeric" ? (
                                <div className="text-slate-600">
                                  Academic entry: {course.academicScore != null
                                    ? `${course.academicScore}${course.scoreType ? ` ${course.scoreType}` : ""}`
                                    : "verified numeric requirement"}
                                  {course.requirementStatus.academic.sourceUrl && (
                                    <a
                                      href={course.requirementStatus.academic.sourceUrl}
                                      target="_blank"
                                      rel="noreferrer"
                                      className="ml-1 font-medium text-blue-700 underline"
                                    >
                                      Official source
                                    </a>
                                  )}
                                </div>
                              ) : (
                                <div className="rounded border border-amber-200 bg-amber-50 p-1.5 text-amber-900">
                                  <span className="font-semibold">
                                    Academic requirement {course.requirementStatus.academic.state === "missing" ? "missing" : "unverified"}
                                  </span>
                                  {course.requirementStatus.academic.sourceUrl && (
                                    <a
                                      href={course.requirementStatus.academic.sourceUrl}
                                      target="_blank"
                                      rel="noreferrer"
                                      className="ml-1 font-medium underline"
                                    >
                                      Check official source
                                    </a>
                                  )}
                                </div>
                              )}
                              {requirementStatusNeedsSource(course.requirementStatus) && (
                                <Button
                                  type="button"
                                  variant="link"
                                  size="sm"
                                  className="h-auto p-0 text-xs"
                                  onClick={() => {
                                    const candidates = stagedCourses
                                      .filter((candidate) =>
                                        (candidate.id === course.id || selectedIds.has(candidate.id))
                                        && requirementStatusNeedsSource(candidate.requirementStatus),
                                      )
                                      .sort((a, b) =>
                                        a.id === course.id ? -1 : b.id === course.id ? 1 : 0,
                                      );
                                    setRequirementReportJobId(reviewJobId);
                                    setRequirementRecoveryCourses(candidates.map((candidate) => {
                                      const academicUnresolved = candidate.requirementStatus?.academic.state === "missing"
                                        || candidate.requirementStatus?.academic.state === "unverified";
                                      const englishUnresolved = candidate.requirementStatus?.englishComponents.state === "missing"
                                        || candidate.requirementStatus?.englishComponents.state === "unknown";
                                      const fields: CourseReportPrefillCourse["fields"] = [
                                        ...(englishUnresolved ? ["english" as const] : []),
                                        ...(academicUnresolved ? ["other" as const] : []),
                                      ];
                                      const missing = [
                                        ...(academicUnresolved ? ["academic entry requirement"] : []),
                                        ...(englishUnresolved ? ["English requirement components"] : []),
                                      ];
                                      return {
                                        courseName: candidate.courseName,
                                        courseUrl: candidate.courseWebsite,
                                        fields,
                                        description: `Source verification needed for ${candidate.courseName}: ${missing.join(" and ")}.`,
                                      };
                                    }));
                                    setRequirementRecoveryRequest((request) => request + 1);
                                  }}
                                >
                                  Add an official source for recovery
                                </Button>
                              )}
                            </div>
                          )}
                          {/* Quality issue chips */}
                          {qData?.issues && qData.issues.length > 0 && (
                            <div className="flex flex-wrap gap-1 mt-1">
                              {qData.issues.slice(0, 4).map((issue, i) => (
                                <span key={i} className={`inline-flex text-[10px] px-1.5 py-0.5 rounded font-medium ${
                                  issue.severity === "critical" ? "bg-red-100 text-red-800" :
                                  issue.severity === "warning"  ? "bg-yellow-100 text-yellow-800" :
                                  "bg-gray-100 text-gray-600"
                                }`}>{issue.label}</span>
                              ))}
                              {qData.issues.length > 4 && (
                                <span className="text-[10px] text-muted-foreground">+{qData.issues.length - 4} more</span>
                              )}
                            </div>
                          )}
                        </td>
                        <td className="p-2 text-center">
                          {course.completeness != null && !requirementRepairFields(course).length ? (
                            <span className={`inline-block px-1.5 py-0.5 rounded text-xs font-semibold ${
                              course.completeness >= 80 ? "bg-green-100 text-green-700" :
                              course.completeness >= 50 ? "bg-yellow-100 text-yellow-700" :
                              "bg-red-100 text-red-700"
                            }`}>{course.completeness}%</span>
                          ) : course.requirementStatus && requirementRepairFields(course).length ? (
                            <span className="inline-block rounded bg-amber-100 px-1.5 py-0.5 text-xs font-semibold text-amber-800">
                              {unresolvedRequirementLabel(course.requirementStatus)}
                            </span>
                          ) : <span className="text-gray-300">-</span>}
                        </td>
                        {/* Data Quality cell */}
                        <td className="p-2 text-center align-top">
                          {qData ? (
                            <button
                              onClick={() => toggleQualityExpanded(course.id)}
                              title="Click to see quality breakdown"
                              className={`inline-flex flex-col items-center px-2 py-1 rounded text-xs font-semibold cursor-pointer transition-colors w-full ${
                                qData.tier === "good"   ? "bg-green-100 text-green-800 hover:bg-green-200" :
                                qData.tier === "review" ? "bg-yellow-100 text-yellow-800 hover:bg-yellow-200" :
                                                          "bg-red-100 text-red-800 hover:bg-red-200"
                              }`}
                            >
                              <span className="text-sm font-bold leading-none">{qData.score}%</span>
                              <span className="font-normal text-[10px] leading-none mt-0.5">{qData.label}</span>
                            </button>
                          ) : qualityRefreshState[course.id] === "unavailable" ? (
                            <div role="status" data-testid={`quality-unavailable-${course.id}`} className="text-xs text-amber-700">
                              <span>Quality unavailable</span>
                              <button type="button" className="block mx-auto mt-1 text-blue-700 underline hover:text-blue-900"
                                onClick={() => void retryCourseQuality(course.id).catch(err => {
                                  toast({ title: "Quality refresh failed", description: String(err), variant: "destructive" });
                                })}>
                                Retry quality
                              </button>
                            </div>
                          ) : qualityRefreshState[course.id] === "refreshing" ? (
                            <span role="status" className="text-gray-500 text-xs">Updating quality…</span>
                          ) : <span className="text-gray-300 text-xs">—</span>}
                        </td>
                        <td className="p-2">
                          {course.degreeLevel ? (
                            <Badge variant="outline" className="text-xs">{course.degreeLevel}</Badge>
                          ) : <span className="text-gray-300">-</span>}
                        </td>
                        <td className="p-2 text-gray-600 whitespace-nowrap">
                          {course.duration ? `${course.duration} ${course.durationTerm || ""}` : course.durationReviewStatus?.status === "confirmed_unpublished"
                            ? <DurationReviewNotice status={course.durationReviewStatus} id={course.id}
                                onReport={() => reportNewDurationSource(course)} />
                            : <span className="text-gray-300" title="Duration not verified — source may be unavailable or extraction may have failed">Not verified</span>}
                        </td>
                        <td className="p-2 text-right font-medium whitespace-nowrap">
                          {course.intakeFeeSchedules ? (
                            <IntakeFeeSchedules schedules={course.intakeFeeSchedules.schedules}
                              snapshotMatchesCurrent={course.intakeFeeSchedules.snapshotMatchesCurrent} />
                          ) : members.length > 1 ? (
                            <div className="space-y-1 text-left text-xs" data-testid={`text-campus-fees-${course.id}`}>
                              {selectedFeeLines.map((fee, index) => (
                                <div key={`${fee.location}-${fee.year}-${index}`} className="text-green-700">
                                  <span className="font-medium">{fee.location}:</span> {fee.currency} {fee.amount?.toLocaleString() ?? "fee pending"}{fee.term ? ` / ${fee.term}` : ""}{fee.year ? ` · ${fee.year}` : ""}
                                </div>
                              ))}
                              {!selectedFeeLines.length && <span className="text-amber-600">Fees need review</span>}
                            </div>
                          ) : feeVariantAuthority(course) ? <PublishedFeeVariants course={course} id={course.id}
                            onCourseUpdated={handleFeeCourseUpdated} onRefresh={() => retryCourseQuality(course.id)} /> : course.internationalFee ? (() => {
                            const _CURR_MAP: Record<string, string> = { GBP: "£", USD: "$", EUR: "€", MYR: "RM", NZD: "NZ$", CAD: "CA$", SGD: "S$", AUD: "A$" };
                            const currSym = (course.currency && _CURR_MAP[course.currency]) ? _CURR_MAP[course.currency] : (course.currency ? `${course.currency} ` : "A$");
                            const isFullCourse = (course.feeTerm || "").toLowerCase().includes("full");
                            const dur = course.duration;
                            const hasDuration = Boolean(dur && dur > 0);
                            const annualEquiv = isFullCourse
                              ? annualFeeEquivalentForDisplay(course.internationalFee, dur, course.durationTerm)
                              : null;
                            return (
                              <span>
                                {isFullCourse ? (
                                  <span className="text-amber-700" title={`Full course total: ${currSym}${course.internationalFee.toLocaleString()}`}>
                                    <span className="text-[10px] text-amber-500 block leading-none mb-0.5">full course</span>
                                    {currSym}{course.internationalFee.toLocaleString()}
                                  </span>
                                ) : (
                                  <span className="text-green-700">
                                    {currSym}{course.internationalFee.toLocaleString()}
                                    <span className="text-xs text-gray-400 ml-1">{course.feeTerm ? `/${course.feeTerm}` : " · period not stated"}</span>
                                  </span>
                                )}
                                {isFullCourse && annualEquiv !== null && (
                                  <span className="block text-[10px] text-green-600 leading-none mt-0.5" title="Annual equivalent (÷ duration)">
                                    ≈ {currSym}{annualEquiv.toLocaleString()}/yr
                                  </span>
                                )}
                                {isFullCourse && !hasDuration && (
                                  <span className="block text-[10px] text-red-500 leading-none mt-0.5" title="Cannot compute annual equivalent — duration missing">
                                    ⚠ no duration
                                  </span>
                                )}
                              </span>
                            );
                          })() : (
                            <span className="inline-flex items-center gap-0.5 text-amber-600 text-xs font-medium" title="Missing international fee">
                              <AlertTriangle className="w-3 h-3" />
                            </span>
                          )}
                        </td>
                        <td className="p-2 text-center">
                          {course.requirementStatus?.englishComponents.state === "not_required" ? (
                            <span className="text-xs font-medium text-slate-600">Not required</span>
                          ) : course.requirementStatus?.englishComponents.state === "tbc" ? (
                            <span className="text-xs font-medium text-slate-600" title="Official course and central English pages do not publish an IELTS score for this course">
                              IELTS: TBC by university
                            </span>
                          ) : course.ieltsOverall ? (
                            <span className="inline-flex flex-col text-purple-700 font-medium">
                              <span>{course.ieltsOverall}</span>
                              {course.requirementStatus?.englishComponents.state === "verified" && (
                                <span className="text-[10px] font-medium text-green-700" title="IELTS overall and component requirements have verified source evidence. Other requirements are assessed separately.">
                                  {course.requirementStatus.englishComponents.source === "central"
                                    ? "IELTS verified (central)"
                                    : "IELTS verified"}
                                </span>
                              )}
                              {course.requirementStatus?.englishComponents.state === "overall_only" && (
                                <span
                                  className="text-[10px] font-medium leading-tight text-green-700"
                                  title="The official course page states this IELTS overall score and publishes no band scores. Band fields are left blank, not defaulted."
                                >
                                  IELTS verified (overall only)
                                </span>
                              )}
                              {course.requirementStatus?.englishComponents.state === "unknown" && (
                                <span
                                  className="mt-0.5 text-[10px] font-medium text-amber-700"
                                  title="The extracted score is available, but its English requirements have not been verified."
                                >
                                  Unverified
                                </span>
                              )}
                              {course.requirementStatus?.englishComponents.state !== "overall_only"
                                && course.requirementStatus?.englishComponents.missingFields?.length ? (
                                <span className="mt-0.5 max-w-[130px] text-[10px] font-medium leading-tight text-amber-700">
                                  Missing: {course.requirementStatus.englishComponents.missingFields
                                    .map(readableRequirementField).join(", ")}
                                </span>
                              ) : null}
                              {course.requirementStatus?.englishComponents.sourceUrl && (
                                <a
                                  href={course.requirementStatus.englishComponents.sourceUrl}
                                  target="_blank"
                                  rel="noreferrer"
                                  className="text-[10px] font-medium text-blue-700 underline"
                                >
                                  Official source
                                </a>
                              )}
                            </span>
                          ) : course.requirementStatus?.englishComponents.state === "unknown" ? (
                            <span className="text-xs font-medium text-amber-700">Unverified</span>
                          ) : (
                            <span className="inline-flex flex-col items-center gap-0.5 text-amber-600 text-xs font-medium" title="Missing IELTS Overall">
                              <AlertTriangle className="w-3 h-3" />
                              {course.requirementStatus?.englishComponents.state === "missing"
                                ? <span>
                                    Missing{course.requirementStatus.englishComponents.missingFields?.length
                                      ? `: ${course.requirementStatus.englishComponents.missingFields.map(readableRequirementField).join(", ")}`
                                      : ""}
                                  </span>
                                : null}
                              {course.requirementStatus?.englishComponents.sourceUrl && (
                                <a
                                  href={course.requirementStatus.englishComponents.sourceUrl}
                                  target="_blank"
                                  rel="noreferrer"
                                  className="text-[10px] font-medium text-blue-700 underline"
                                >
                                  Official source
                                </a>
                              )}
                            </span>
                          )}
                        </td>
                        <td className="p-2 text-center">
                          {course.pteOverall ? (
                            <span className="text-orange-600 font-medium">{course.pteOverall}</span>
                          ) : <span className="text-gray-300 text-xs">-</span>}
                        </td>
                        <td className="p-2 text-center">
                          {course.toeflOverall ? (
                            <span className="text-rose-600 font-medium">{course.toeflOverall}</span>
                          ) : <span className="text-gray-300 text-xs">-</span>}
                        </td>
                        <td className="p-2 text-center">
                          {course.cambridgeOverall ? (
                            <span className="text-teal-600 font-medium">{course.cambridgeOverall}</span>
                          ) : <span className="text-gray-300 text-xs">-</span>}
                        </td>
                        <td className="p-2 text-center">
                          {course.duolingoOverall ? (
                            <span className="text-emerald-600 font-medium">{course.duolingoOverall}</span>
                          ) : <span className="text-gray-300 text-xs">-</span>}
                        </td>
                        <td className="p-2 text-xs text-gray-600">
                          {(() => {
                            const months = Array.isArray(course.intakeMonths)
                              ? course.intakeMonths
                              : typeof course.intakeMonths === "string" && course.intakeMonths
                                ? [course.intakeMonths]
                                : null;
                            return months?.length ? (
                              months.map(m => String(m).slice(0, 3)).join(", ")
                            ) : (
                              <span className="inline-flex items-center gap-0.5 text-amber-600 text-xs font-medium" title="Missing intake months">
                                <AlertTriangle className="w-3 h-3" />
                              </span>
                            );
                          })()}
                        </td>
                        <td className="p-2 text-xs text-gray-600">
                          {course.courseLocation || <span className="text-gray-300">-</span>}
                        </td>
                        <td className="p-2 text-xs text-gray-600">
                          {course.studyMode || <span className="text-gray-300">-</span>}
                        </td>
                        <td className="p-2">
                          <div className="flex flex-col items-center gap-1">
                            <div className="flex gap-1 justify-center">
                              <Button
                                size="icon"
                                variant="ghost"
                                className="h-7 w-7 text-slate-600 hover:bg-slate-50"
                                onClick={() => handleOpenReview(course.id)}
                                title="Review evidence"
                              >
                                <Eye className="w-3.5 h-3.5" />
                              </Button>
                              <Button
                                size="icon"
                                variant="ghost"
                                className="h-7 w-7 text-blue-600 hover:bg-blue-50"
                                onClick={() => void openEditCourse(course)}
                                disabled={editLoadingId === course.id}
                                data-testid={`edit-staged-course-${course.id}`}
                                title="Edit"
                              >
                                {editLoadingId === course.id ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Pencil className="w-3.5 h-3.5" />}
                              </Button>
                              <Button
                                size="icon"
                                variant="ghost"
                                className="h-7 w-7 text-purple-600 hover:bg-purple-50"
                                onClick={() => openSourceDialog(course)}
                                title="View raw scrape snapshots (HTML, AI prompt)"
                              >
                                <Database className="w-3.5 h-3.5" />
                              </Button>
                              <Button
                                size="icon"
                                variant="ghost"
                                className="h-7 w-7 text-emerald-600 hover:bg-emerald-50"
                                onClick={() => void runReplay(course.scrapeJobId, course.courseWebsite ?? undefined)}
                                title="Replay extraction for this course from stored snapshot"
                                disabled={!course.courseWebsite}
                              >
                                <RotateCcw className="w-3.5 h-3.5" />
                              </Button>
                              <Button
                                size="icon"
                                variant="ghost"
                                className={`h-7 w-7 ${members.some(isPartTimeOnlyCourse) || qData && qData.score < 60 ? "text-gray-300 cursor-not-allowed" : "text-green-600 hover:bg-green-50"}`}
                                onClick={members.some(isPartTimeOnlyCourse) || qData && qData.score < 60 ? undefined : () => handleApproveSingle(course.id, ids)}
                                disabled={campusProgress !== null || approvingId === course.id || members.some(isPartTimeOnlyCourse) || (qData !== undefined && qData.score < 60)}
                                title={members.some(isPartTimeOnlyCourse) ? PART_TIME_APPROVAL_REASON : qData && qData.score < 60 ? `Cannot approve — Data Quality Failure (score ${qData.score}%)` : "Approve and publish this course"}
                                data-testid={`button-approve-logical-course-${course.id}`}
                              >
                                {approvingId === course.id ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Check className="w-3.5 h-3.5" />}
                              </Button>
                              <Button
                                size="icon"
                                variant="ghost"
                                className="h-7 w-7 text-red-600 hover:bg-red-50"
                                onClick={() => handleRejectSingle(ids)}
                                title="Reject"
                                data-testid={`button-reject-logical-course-${course.id}`}
                              >
                                <Trash2 className="w-3.5 h-3.5" />
                              </Button>
                            </div>
                            {qData && qData.score < 60 && (
                              <span
                                className="text-[10px] font-semibold text-red-800 bg-red-50 border border-red-300 rounded px-1.5 py-0.5 whitespace-nowrap"
                                title={`Data Quality Failure — score ${qData.score}%. Fix issues before approving.`}
                              >
                                ⛔ QF — blocked
                              </span>
                            )}
                            {members.some(isPartTimeOnlyCourse) && (
                              <span
                                data-testid={`part-time-blocked-${course.id}`}
                                className="text-[10px] font-semibold text-red-800 bg-red-50 border border-red-300 rounded px-1.5 py-0.5 whitespace-nowrap"
                                title={PART_TIME_APPROVAL_REASON}
                              >
                                Blocked — Part-time only
                              </span>
                            )}
                          </div>
                        </td>
                      </tr>
                      {/* Quality breakdown expansion panel */}
                      {qExpanded && qData?.breakdown && (
                        <tr key={`q-${course.id}`}>
                          <td colSpan={17} className="p-0 border-b border-indigo-100 bg-indigo-50/40">
                            <div className="px-4 py-3">
                              <div className="flex items-start justify-between gap-4 mb-3">
                                <p className="text-xs font-semibold text-indigo-700 uppercase tracking-wide">
                                  Quality Breakdown — {course.courseName}
                                </p>
                                {/* Score deduction math */}
                                <div className="shrink-0 bg-white rounded border border-indigo-100 px-3 py-2 min-w-[200px]">
                                  <p className="text-[10px] font-semibold text-gray-500 uppercase tracking-wide mb-1">Why this score?</p>
                                  <div className="space-y-0.5">
                                    <div className="flex justify-between text-[10px] text-gray-500">
                                      <span>Base score</span>
                                      <span className="font-semibold text-gray-700">100</span>
                                    </div>
                                    {qData.issues.map((issue, i) => {
                                      const deduction = issue.severity === "critical" ? 25 : issue.severity === "warning" ? 10 : 2;
                                      return (
                                        <div key={i} className="flex justify-between text-[10px]">
                                          <span className={
                                            issue.severity === "critical" ? "text-red-700" :
                                            issue.severity === "warning"  ? "text-yellow-700" :
                                            "text-gray-500"
                                          }>{issue.label}</span>
                                          <span className={`font-semibold ${issue.severity === "critical" ? "text-red-700" : issue.severity === "warning" ? "text-yellow-700" : "text-gray-500"}`}>
                                            −{deduction}
                                          </span>
                                        </div>
                                      );
                                    })}
                                    <div className="flex justify-between text-[10px] font-bold border-t border-gray-200 pt-1 mt-1">
                                      <span className="text-gray-700">Final score</span>
                                      <span className={
                                        qData.score >= 85 ? "text-green-700" :
                                        qData.score >= 60 ? "text-yellow-700" :
                                        "text-red-700"
                                      }>{qData.score}%</span>
                                    </div>
                                  </div>
                                </div>
                              </div>
                              <div className="grid grid-cols-3 gap-2 sm:grid-cols-6">
                                {(Object.entries(qData.breakdown) as [string, CourseQualityBreakdown][]).map(([field, bd]) => {
                                  const fieldLabel: Record<string, string> = {
                                    fee: "Fee", ielts: "IELTS / English",
                                    location: "Location", study_mode: "Study Mode",
                                    degree_level: "Degree Level", course_name: "Course Name",
                                  };
                                  const qualityColor =
                                    !bd.fill           ? "text-gray-400" :
                                    bd.quality === "good"   ? "text-green-700" :
                                    bd.quality === "medium" ? "text-yellow-700" :
                                                              "text-orange-700";
                                  const qualityIcon =
                                    !bd.fill           ? "—" :
                                    bd.quality === "good"   ? "✓ Good" :
                                    bd.quality === "medium" ? "⚠ Medium" :
                                                              "✗ Low";
                                  return (
                                    <div key={field} className="rounded border border-gray-200 bg-white px-2.5 py-2">
                                      <div className="flex items-center justify-between gap-1 mb-1">
                                        <span className="text-[10px] font-semibold text-gray-600 uppercase tracking-wide truncate">{fieldLabel[field] ?? field}</span>
                                        <span className={`text-[10px] font-semibold shrink-0 ${qualityColor}`}>{qualityIcon}</span>
                                      </div>
                                      {bd.issues.length > 0 ? (
                                        <ul className="space-y-0.5">
                                          {bd.issues.map((msg, i) => (
                                            <li key={i} className="text-[10px] text-gray-500 leading-snug">{msg}</li>
                                          ))}
                                        </ul>
                                      ) : (
                                        <p className="text-[10px] text-gray-300">{bd.fill ? "No issues" : "Not filled"}</p>
                                      )}
                                    </div>
                                  );
                                })}
                              </div>
                            </div>
                          </td>
                        </tr>
                      )}
                      </Fragment>);
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          </CardContent>
        </Card>
        );
      })()}

      {showReview && stagedCourses.length === 0 && (
        <Card className="border-2 border-green-100">
          <CardContent className="p-10 text-center">
            <CheckCircle2 className="w-10 h-10 text-green-500 mx-auto mb-3" />
            <h3 className="font-semibold text-lg">All courses reviewed</h3>
            <p className="text-muted-foreground text-sm mt-1">All scraped courses have been approved or rejected.</p>
          </CardContent>
        </Card>
      )}
      {showReview && stagedCourses.length === 0 && assistantPanel && (
        <section className="mt-4" aria-label="Review conversation" data-testid="review-assistant-zero-pending">{assistantPanel}</section>
      )}

      {universityResults.length > 0 && (() => {
        const totalUniPages = Math.max(1, Math.ceil(universityResults.length / UNIVERSITY_RESULTS_PAGE_SIZE));
        const safeUniPage = Math.min(universityResultsPage, totalUniPages);
        const startIdx = (safeUniPage - 1) * UNIVERSITY_RESULTS_PAGE_SIZE;
        const pageRows = universityResults.slice(startIdx, startIdx + UNIVERSITY_RESULTS_PAGE_SIZE);
        return (
        <Card className="border border-gray-200" data-testid="card-university-scrape-results">
          <CardHeader className="pb-3">
            <div className="flex items-center justify-between gap-2">
              <div>
                <CardTitle className="text-base">University Scrape Results</CardTitle>
                <p className="text-xs text-muted-foreground mt-0.5">
                  Latest scrape status and live review counts per university — always available even when no scrape is running.
                </p>
              </div>
              <Button variant="outline" size="sm" onClick={fetchUniversityResults} className="h-7 text-xs">
                <RefreshCw className="w-3 h-3 mr-1" /> Refresh
              </Button>
            </div>
          </CardHeader>
          <CardContent className="pt-0">
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead>
                  <tr className="border-b text-left text-gray-500">
                    <th className="py-2 pr-3 font-medium">University</th>
                    <th className="py-2 px-2 font-medium">Latest Run</th>
                    <th className="py-2 px-2 font-medium text-right">Pending</th>
                    <th className="py-2 px-2 font-medium text-right">Held</th>
                    <th className="py-2 px-2 font-medium text-right">Excluded</th>
                    <th className="py-2 pl-3 font-medium text-right">Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-100">
                  {pageRows.map((row) => (
                    <tr key={row.universityId} className="hover:bg-gray-50/70">
                      <td className="py-2 pr-3 font-medium text-gray-900">{row.universityName}</td>
                      <td className="py-2 px-2">
                        <Badge variant="outline" className="text-[10px]">
                          {row.latestStatus ?? "staged"}
                        </Badge>
                      </td>
                      <td className="py-2 px-2 text-right tabular-nums">
                        <span className="font-semibold text-green-700">{row.pendingCount}</span>
                        {row.tbcCount > 0 && (
                          <span className="ml-1 text-[10px] text-amber-700">({row.tbcCount} TBC)</span>
                        )}
                      </td>
                      <td className="py-2 px-2 text-right tabular-nums">
                        <span className={row.heldCount > 0 ? "font-semibold text-amber-700" : "text-gray-400"}>
                          {row.heldCount}
                        </span>
                      </td>
                      <td className="py-2 px-2 text-right tabular-nums text-gray-500">{row.excludedCount}</td>
                      <td className="py-2 pl-3 text-right">
                        <Button
                          size="sm"
                          variant="outline"
                          className="h-7 text-xs"
                          disabled={!row.latestJobId && row.pendingCount === 0}
                          onClick={() => {
                            setSelectedUni(String(row.universityId));
                            if (row.latestJobId) {
                              void loadStagedCourses(row.latestJobId, false);
                            }
                          }}
                        >
                          Open Review
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {totalUniPages > 1 && (
              <div className="flex items-center justify-between gap-2 pt-3 mt-2 border-t text-xs text-muted-foreground">
                <span>
                  Showing {startIdx + 1}–{Math.min(startIdx + UNIVERSITY_RESULTS_PAGE_SIZE, universityResults.length)} of {universityResults.length} universities
                </span>
                <div className="flex items-center gap-1.5">
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-7 px-2.5 text-xs"
                    disabled={safeUniPage <= 1}
                    onClick={() => setUniversityResultsPage((p) => Math.max(1, p - 1))}
                  >
                    Previous
                  </Button>
                  <span className="px-2 tabular-nums">
                    Page {safeUniPage} of {totalUniPages}
                  </span>
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-7 px-2.5 text-xs"
                    disabled={safeUniPage >= totalUniPages}
                    onClick={() => setUniversityResultsPage((p) => Math.min(totalUniPages, p + 1))}
                  >
                    Next
                  </Button>
                </div>
              </div>
            )}
          </CardContent>
        </Card>
        );
      })()}

      {/* Force-cancel confirmation dialog — replaces native browser confirm() */}
      <Dialog open={showForceCancelDialog} onOpenChange={setShowForceCancelDialog}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-red-700">
              <StopCircle className="w-5 h-5 shrink-0" />
              Cancel All Running Scrapes?
            </DialogTitle>
          </DialogHeader>
          <p className="text-sm text-gray-600">
            This will immediately stop every active scrape job and reset the scraper.
            Any in-progress results will be lost. This cannot be undone.
          </p>
          <DialogFooter className="gap-2 sm:gap-0">
            <Button variant="outline" onClick={() => setShowForceCancelDialog(false)}>
              Keep Running
            </Button>
            <Button
              variant="destructive"
              className="bg-red-600 hover:bg-red-700"
              onClick={executeForceCancelAll}
            >
              <StopCircle className="w-4 h-4 mr-2" />
              Cancel All
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={showBulkRejectDialog} onOpenChange={(o) => { if (!o) setShowBulkRejectDialog(false); }}>
        <DialogContent className="max-w-sm">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2 text-red-700">
              <XCircle className="w-5 h-5 shrink-0" />
              Reject All Pending Courses?
            </DialogTitle>
          </DialogHeader>
          <p className="text-sm text-gray-600">
            This will reject all <strong>{stagedCourses.length}</strong> pending course(s).
            They will be marked with reason <code className="bg-gray-100 px-1 rounded text-xs">bulk_reset</code>, which allows them to be re-staged immediately on the next scrape run.
          </p>
          <DialogFooter className="gap-2 sm:gap-0">
            <Button variant="outline" onClick={() => setShowBulkRejectDialog(false)} disabled={bulkRejecting}>
              Cancel
            </Button>
            <Button
              variant="destructive"
              className="bg-red-600 hover:bg-red-700"
              onClick={handleBulkRejectAll}
              disabled={bulkRejecting}
            >
              {bulkRejecting ? <Loader2 className="w-4 h-4 mr-2 animate-spin" /> : <XCircle className="w-4 h-4 mr-2" />}
              Reject All
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* ── Fix Selected: Preview Dialog ───────────────────────────────────── */}
      <Dialog open={showFixPreviewDialog} onOpenChange={(open) => {
        setShowFixPreviewDialog(open);
        if (!open) {
          resetForcedFixFields();
        }
      }}>
        <DialogContent className="flex h-[calc(100dvh-2rem)] max-h-[calc(100dvh-2rem)] max-w-lg flex-col overflow-hidden sm:h-auto">
          <DialogHeader className="shrink-0 pr-6">
            <DialogTitle className="flex items-center gap-2">
              <Sparkles className="w-5 h-5 text-blue-600" />
              Review Before Smart Fix
            </DialogTitle>
            <DialogDescription>
              Review the pending re-extraction action before applying it to the selected courses.
            </DialogDescription>
          </DialogHeader>
          {fixAnalysis && (
            <div className="min-h-0 flex-1 space-y-4 overflow-y-auto pr-1">
              <div className="bg-muted/50 rounded-lg p-3 flex items-center justify-between text-sm">
                <span className="font-medium">{fixAnalysis.total} course{fixAnalysis.total !== 1 ? "s" : ""} selected</span>
                {fixAnalysis.total - fixAnalysis.courses_with_url > 0 && (
                  <span className="text-muted-foreground">{fixAnalysis.total - fixAnalysis.courses_with_url} will be skipped (no URL)</span>
                )}
              </div>

              <div>
                <p className="text-xs font-semibold text-muted-foreground uppercase tracking-wide mb-2">Detected Issues</p>
                {stagedCourses.some((course) => selectedIds.has(course.id) && course.durationReviewStatus?.status === "confirmed_unpublished") && (
                  <p className="mb-2 text-xs text-amber-800" data-testid="text-duration-unpublished-fix">
                    Verified unpublished duration is not a numeric fix. Report a new official URL on the course row to recheck when new evidence is available.
                  </p>
                )}
                {actionableFixIssues.length === 0 ? (
                  <p className="text-sm text-muted-foreground">
                    No additional legacy-field gaps were detected. Any unresolved requirement statuses shown below are still included.
                  </p>
                ) : (
                  <div className="space-y-1.5">
                    {actionableFixIssues.map(issue => (
                      <div key={issue.field} className="flex items-center justify-between text-sm">
                        <span>{issue.label}</span>
                        <span className="font-medium text-orange-700 bg-orange-50 border border-orange-200 rounded px-2 py-0.5 text-xs">
                          {issue.field === "duration"
                            ? `${issue.missing - (issue.confirmed_unpublished ?? 0)} need a duration check`
                            : `${issue.missing} course${issue.missing !== 1 ? "s" : ""}`}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
                {(() => {
                  const requirementFields = Array.from(new Set(
                    stagedCourses
                      .filter((course) => selectedIds.has(course.id))
                      .flatMap(requirementRepairFields),
                  ));
                  if (!requirementFields.length) return null;
                  const labels: Record<string, string> = {
                    academic_level: "academic level",
                    academic_score: "academic score",
                    score_type: "score type",
                    other_requirement: "qualification text",
                    english_requirements: "English test components",
                  };
                  return (
                    <p className="mt-2 rounded border border-amber-200 bg-amber-50 p-2 text-xs text-amber-900">
                      Selected requirement fields: {requirementFields.map((field) => labels[field] ?? field).join(", ")}. Unsupported automatic checks will be reported separately.
                    </p>
                  );
                })()}
              </div>

              <div className="text-sm text-muted-foreground border-t pt-3">
                <strong>Action:</strong> Smart Fix checks selected issues against saved official course sources and current extraction rules. Where configured, it can refresh central fee and English-requirement evidence. It does not search the general web. Unsupported checks and unavailable evidence are reported separately. Review changes before publishing.
              </div>

              <div className="border-t pt-3 space-y-3">
                <div>
                  <p className="text-xs font-semibold text-muted-foreground uppercase tracking-wide">Force corrections</p>
                  <p className="mt-1 text-sm text-muted-foreground">
                    Select a field only when its existing value is incorrect. Existing values will be overwritten.
                  </p>
                </div>
                {FORCEABLE_FIX_FIELDS.map(({ field, label }) => {
                  const isForced = forceFields.includes(field);
                  return (
                    <div key={field} className="rounded-md border p-3 space-y-2">
                      <label className="flex items-center gap-2 text-sm font-medium cursor-pointer">
                        <input
                          type="checkbox"
                          checked={isForced}
                          onChange={(event) => {
                            if (event.target.checked) {
                              setForceFields((current) => [...current, field]);
                            } else {
                              setForceFields((current) => current.filter((currentField) => currentField !== field));
                              setForceReasons((current) => {
                                const { [field]: _removed, ...remaining } = current;
                                return remaining;
                              });
                            }
                          }}
                        />
                        Force {label}
                      </label>
                      {isForced && (
                        <div>
                          <label htmlFor={`force-reason-${field}`} className="text-xs font-medium">
                            Correction reason <span className="text-red-600">*</span>
                          </label>
                          <Textarea
                            id={`force-reason-${field}`}
                            rows={2}
                            className="mt-1"
                            value={forceReasons[field] ?? ""}
                            onChange={(event) => setForceReasons((current) => ({
                              ...current,
                              [field]: event.target.value,
                            }))}
                            placeholder={`Why should the existing ${label.toLowerCase()} be overwritten?`}
                          />
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>

              {fixingSelected && fixProgress && (
                <div className="rounded-md border border-blue-200 bg-blue-50 p-3 text-sm text-blue-800">
                  <div>Background Fix progress: <strong>{fixProgress.completed} of {fixProgress.total}</strong> processed.</div>
                  {bulkFixJob && (
                    <div className="mt-1 text-xs">
                      {bulkFixJob.queued} queued · {bulkFixJob.running} running · <FixFieldCounts results={bulkFixJob.results} requested={bulkFixJob.targetFields} /> · {bulkFixJob.failed} failed
                      {(bulkFixJob.sourceUnchecked ?? 0) > 0 && ` · ${bulkFixJob.sourceUnchecked} not checked (time limit)`}
                      {bulkFixJob.smart && ` · ${bulkFixJob.notAttempted ?? 0} not attempted`}
                    </div>
                  )}
                  <div className="mt-1 text-xs">You can close this page. The repair will keep running.</div>
                </div>
              )}

            </div>
          )}
          <DialogFooter className="shrink-0 gap-2 border-t bg-background pt-4 sm:gap-0">
            <Button variant="outline" onClick={() => {
              setShowFixPreviewDialog(false);
              resetForcedFixFields();
            }}>
              {fixingSelected ? "Close" : "Cancel"}
            </Button>
            <Button
              onClick={handleConfirmFix}
              disabled={fixingSelected || forceFields.some((field) => !forceReasons[field]?.trim())
                || (actionableFixIssues.length === 0 && forceFields.length === 0 && !stagedCourses.some(
                  (course) => selectedIds.has(course.id) && requirementRepairFields(course).length > 0,
                ))}
              className="bg-blue-600 hover:bg-blue-700 text-white"
            >
              {fixingSelected ? <Loader2 className="w-4 h-4 mr-2 animate-spin" /> : <Sparkles className="w-4 h-4 mr-2" />}
              {fixingSelected && fixProgress
                ? `Fixing ${fixProgress.completed}/${fixProgress.total}`
                : `Confirm Smart Fix (${fixAnalysis?.total ?? 0})`}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* ── Fix Selected: Results Dialog ────────────────────────────────────── */}
      <Dialog open={showFixResultsDialog} onOpenChange={(o) => { if (!o) setShowFixResultsDialog(false); }}>
        <DialogContent className="max-w-lg max-h-[90dvh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Sparkles className="w-5 h-5 text-blue-600" />
              Fix Results
            </DialogTitle>
            <DialogDescription>
              Review the completed re-extraction summary for the selected courses.
            </DialogDescription>
          </DialogHeader>
          {fixResults && (
            <div className="space-y-4">
              <div className="bg-muted/50 rounded-lg p-3 flex items-center justify-between text-sm">
                <div className="flex items-center gap-3">
                  <span className="font-medium">Processed {fixResults.smart ? fixResults.total : fixResults.total - fixResults.errors} of {fixResults.total}</span>
                  {fixResults.skipped > 0 && <span className="text-muted-foreground">· {fixResults.skipped} not attempted</span>}
                  {!fixResults.smart && fixResults.noProgressResults.length > 0 && (
                    <span className="text-amber-700">· {fixResults.noProgressResults.length} checked — {requiresEnglishVerification(fixResults.requestedFields) ? "unresolved" : "unchanged"}</span>
                  )}
                  {fixResults.errors > 0 && <span className="text-red-600">· {fixResults.errors} failed</span>}
                </div>
                <span className={`text-xs font-semibold px-2 py-0.5 rounded-full border ${
                  ["Successful", "Field values corrected"].includes(getFixResultHeading(fixResults))
                    ? "bg-green-50 text-green-700 border-green-200" :
                  getFixResultHeading(fixResults) === "Partially successful"
                    ? "bg-orange-50 text-orange-700 border-orange-200" :
                  getFixResultHeading(fixResults) === "No progress"
                    ? "bg-amber-50 text-amber-700 border-amber-200" :
                  "bg-red-50 text-red-700 border-red-200"
                }`}>
                  {getFixResultHeading(fixResults)}
                </span>
              </div>

              {!fixResults.smart && (
                <FixFieldCounts results={fixResults.courseResults ?? []} requested={fixResults.requestedFields} />
              )}

              {getFixResultHeading(fixResults) === "No progress" && (
                <div className="rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">
                  {fixResults.smart
                    ? "No selected issue resolution was verified. See the grouped reasons below for unchanged, skipped or already-resolved work."
                    : "The requested fields are still missing. Other metadata or source changes did not fix the selected issues."}
                </div>
              )}

              {fixResults.smart && (
                <SmartFixDetails
                  result={fixResults}
                  onReport={reviewJobId && bulkFixJob?.sourceJobId === reviewJobId ? (row) => {
                    const course = stagedCourses.find((course) => course.id === row.id);
                    if (!course) return;
                    setRequirementReportJobId(reviewJobId);
                    setRequirementRecoveryCourses([smartFixReportPrefill(row, course)]);
                    setShowFixResultsDialog(false);
                    setRequirementRecoveryRequest((current) => current + 1);
                  } : undefined}
                />
              )}
              {!fixResults.smart && fixResults.noProgressResults.length > 0 && (
                <div className="rounded-lg border border-amber-200 bg-amber-50 p-3">
                  <p className="text-xs font-semibold uppercase tracking-wide text-amber-800">
                    Checked — {requiresEnglishVerification(fixResults.requestedFields) ? "unresolved" : "unchanged"}
                  </p>
                  <div className="mt-2 space-y-1 text-sm text-amber-800">
                    {fixResults.noProgressResults.map((result) => (
                      <p key={result.id}>
                        {result.courseName
                          ? `${result.courseName} (Course ${result.id})`
                          : `Course ${result.id}`}
                        {result.reason ? ` — ${result.reason}` : ""}
                      </p>
                    ))}
                  </div>
                </div>
              )}

              {!fixResults.smart && fixResults.failedResults.length > 0 && (
                <div className="rounded-lg border border-red-200 bg-red-50 p-3">
                  <p className="text-xs font-semibold uppercase tracking-wide text-red-800">Failed</p>
                  <div className="mt-2 space-y-1 text-sm text-red-800">
                    {fixResults.failedResults.map((result) => (
                      <p key={result.id}>
                        {result.courseName ? `${result.courseName} (Course ${result.id})` : `Course ${result.id}`}
                        {result.error ? ` — ${result.error}` : ""}
                        {result.checkedUrl && <> <a className="underline" href={result.checkedUrl} target="_blank" rel="noopener noreferrer">Official page checked</a></>}
                      </p>
                    ))}
                  </div>
                </div>
              )}

              {(fixResults.valueUpdatedFields.length > 0 || fixResults.provenanceOnlyFields.length > 0) && (
                <div className="space-y-3">
                  {fixResults.valueUpdatedFields.length > 0 && (
                    <div className="rounded-lg border border-slate-200 bg-slate-50 p-3">
                      <p className="text-xs font-semibold uppercase tracking-wide text-slate-700">
                        {fixResults.valueUpdatedFields.some((field) => isRequestedFixField(field, fixResults.requestedFields))
                          ? "Requested values updated"
                          : "Other metadata updated — requested fields unchanged"}
                      </p>
                      <p className="mt-1 text-sm text-slate-700">
                        {fixResults.valueUpdatedFields.map(field => FIX_FIELD_LABELS[field] ?? field).join(", ")}
                      </p>
                    </div>
                  )}
                  {fixResults.provenanceOnlyFields.length > 0 && (
                    <div className="rounded-lg border border-blue-200 bg-blue-50 p-3">
                      <p className="text-xs font-semibold uppercase tracking-wide text-blue-800">Sources refreshed — values unchanged</p>
                      <p className="mt-1 text-sm text-blue-700">
                        {fixResults.provenanceOnlyFields.map(field => FIX_FIELD_LABELS[field] ?? field).join(", ")}
                      </p>
                    </div>
                  )}
                </div>
              )}

              {fixResults.beforeIssues.length > 0 && (
                <div>
                  <p className="text-xs font-semibold text-muted-foreground uppercase tracking-wide mb-2">Before vs After</p>
                  <div className="border rounded-lg overflow-hidden">
                    <table className="w-full text-sm">
                      <thead>
                        <tr className="bg-muted/50 border-b">
                          <th className="text-left px-3 py-2 font-medium text-xs text-muted-foreground">Field</th>
                          <th className="text-center px-3 py-2 font-medium text-xs text-muted-foreground">Before</th>
                          <th className="text-center px-3 py-2 font-medium text-xs text-muted-foreground">After</th>
                          <th className="text-center px-3 py-2 font-medium text-xs text-muted-foreground">Change</th>
                        </tr>
                      </thead>
                      <tbody>
                        {fixResults.beforeIssues.map((before, idx) => {
                          const after = fixResults.afterIssues.find(a => a.field === before.field);
                          const afterMissing = fixResults.afterAnalysisComplete
                            ? (after?.missing ?? 0)
                            : before.missing;
                          const improvement = before.missing - afterMissing;
                          return (
                            <tr key={before.field} className={idx > 0 ? "border-t" : ""}>
                              <td className="px-3 py-2 text-xs">{FIX_FIELD_LABELS[before.field] ?? before.label}</td>
                              <td className="text-center px-3 py-2 text-xs text-red-600">{before.missing} missing</td>
                              <td className="text-center px-3 py-2 text-xs text-green-700">{fixResults.afterAnalysisComplete ? `${afterMissing} missing` : "Not verified"}</td>
                              <td className="text-center px-3 py-2 text-xs font-medium">
                                {improvement > 0 ? (
                                  <span className="text-green-600">−{improvement} ✓</span>
                                ) : improvement < 0 ? (
                                  <span className="text-red-600">+{Math.abs(improvement)}</span>
                                ) : (
                                  <span className="text-muted-foreground">—</span>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </div>
          )}
          <DialogFooter>
            <Button onClick={() => setShowFixResultsDialog(false)}>Close</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!rejectingIds} onOpenChange={(o) => {
        if (!o) {
          setRejectingIds(null);
          setRejectReason("");
          setRejectFieldKey("general");
        }
      }}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>Reject With Reason</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div className="text-sm text-muted-foreground">
              Describe what was wrong on this university's website so the next rerun can use that guidance and produce more accurate data. This feedback is scoped to this university and its similar page layouts, not copied to other universities.
            </div>
            <div>
              <label className="text-sm font-medium">Field</label>
              <Select value={rejectFieldKey} onValueChange={setRejectFieldKey}>
                <SelectTrigger className="mt-1">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="general">General / whole course</SelectItem>
                  <SelectItem value="internationalFee">International Fee</SelectItem>
                  <SelectItem value="courseLocation">Course Location</SelectItem>
                  <SelectItem value="ieltsOverall">English Requirement</SelectItem>
                  <SelectItem value="courseName">Wrong Page / Course Match</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div>
              <label className="text-sm font-medium">Reject reason</label>
              <Textarea
                rows={4}
                className="mt-1"
                value={rejectReason}
                onChange={(e) => setRejectReason(e.target.value)}
                placeholder="Example: On this university site, intake is shown under Start Date / Class start date, and location is under Campus Location. Use those labels for rerun. Do not copy this rule to other universities."
              />
            </div>
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => {
                setRejectingIds(null);
                setRejectReason("");
                setRejectFieldKey("general");
              }}
            >
              Cancel
            </Button>
            <Button variant="destructive" onClick={submitReject} disabled={!rejectReason.trim() || rejectSubmitting}>
              {rejectSubmitting ? "Rejecting…" : "Reject And Save University Feedback"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!reviewDetail} onOpenChange={(o) => { if (!o) setReviewDetail(null); }}>
        <DialogContent className="max-w-5xl max-h-[90vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>Evidence Review</DialogTitle>
          </DialogHeader>
          {reviewDetail && <EvidenceDialogContent reviewDetail={reviewDetail} />}
        </DialogContent>
      </Dialog>

      <Dialog open={!!editingCourse} onOpenChange={(o) => { if (!o) requestCloseEditCourse(); }}>
        <DialogContent className="max-w-2xl max-h-[85vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>Edit Scraped Course</DialogTitle>
            <DialogDescription>Review and save the details for this staged course.</DialogDescription>
          </DialogHeader>
          {recoverableDraft && editingCourse && editSession.current?.reviewerId === reviewer?.id && (
            <div role="status" data-testid="course-draft-recovery" className="rounded-md border border-amber-300 bg-amber-50 p-3 text-sm">
              <p>An unfinished edit for this course was found on this browser. Restore it or discard it. Nothing is saved to the course until you choose Save Changes.</p>
              <div className="mt-2 flex gap-2">
                <Button size="sm" onClick={() => {
                  setEditingCourse({ ...editingCourse, ...recoverableDraft.changes });
                  setRecoverableDraft(null);
                }}>Restore draft</Button>
                <Button size="sm" variant="outline" onClick={() => {
                  if (editSession.current?.draftKey) {
                    try { localStorage.removeItem(editSession.current.draftKey); } catch { /* storage unavailable */ }
                  }
                  setRecoverableDraft(null);
                }}>Discard draft</Button>
              </div>
            </div>
          )}
          {editingCourse && (
            <div className="grid grid-cols-2 gap-4">
              <div className="col-span-2">
                <label className="text-xs font-medium text-gray-500 mb-1 block">Course Name</label>
                <Input value={editingCourse.courseName} onChange={(e) => setEditingCourse({ ...editingCourse, courseName: e.target.value })} />
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Category</label>
                <Input value={editingCourse.category || ""} onChange={(e) => setEditingCourse({ ...editingCourse, category: e.target.value || null })} />
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Sub Category</label>
                <Input value={editingCourse.subCategory || ""} onChange={(e) => setEditingCourse({ ...editingCourse, subCategory: e.target.value || null })} />
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Degree Level</label>
                <Select value={editingCourse.degreeLevel || ""} onValueChange={(v) => setEditingCourse({ ...editingCourse, degreeLevel: v || null })}>
                  <SelectTrigger><SelectValue placeholder="Select..." /></SelectTrigger>
                  <SelectContent>
                    {optionsIncludingCurrent(DEGREE_LEVELS, editingCourse.degreeLevel).map((level) => (
                      <SelectItem key={level} value={level}>{level}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Study Mode</label>
                <Select value={editingCourse.studyMode || ""} onValueChange={(v) => setEditingCourse({ ...editingCourse, studyMode: v || null })}>
                  <SelectTrigger><SelectValue placeholder="Select..." /></SelectTrigger>
                  <SelectContent>
                    {optionsIncludingCurrent(STUDY_MODES, editingCourse.studyMode).map((mode) => (
                      <SelectItem key={mode} value={mode}>{mode}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Duration</label>
                <div className="flex gap-2">
                  <Input type="number" value={editingCourse.duration ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, duration: e.target.value ? parseFloat(e.target.value) : null })} className="w-24" />
                  <Select value={editingCourse.durationTerm || ""} onValueChange={(v) => setEditingCourse({ ...editingCourse, durationTerm: v || null })}>
                    <SelectTrigger className="w-28"><SelectValue placeholder="Term" /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="Year">Year</SelectItem>
                      <SelectItem value="Month">Month</SelectItem>
                      <SelectItem value="Week">Week</SelectItem>
                      <SelectItem value="Day">Day</SelectItem>
                      <SelectItem value="Semester">Semester</SelectItem>
                      <SelectItem value="Trimester">Trimester</SelectItem>
                      <SelectItem value="Quarter">Quarter</SelectItem>
                      <SelectItem value="Term">Term</SelectItem>
                      <SelectItem value="Hour">Hour</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Study Load</label>
                <Select value={editingCourse.studyLoad || ""} onValueChange={(v) => setEditingCourse({ ...editingCourse, studyLoad: v || null })}>
                  <SelectTrigger><SelectValue placeholder="Select..." /></SelectTrigger>
                  <SelectContent>
                    {optionsIncludingCurrent(STUDY_LOADS, editingCourse.studyLoad).map((load) => (
                      <SelectItem key={load} value={load}>{load}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="col-span-2 border-t pt-3">
                <h4 className="text-sm font-semibold text-gray-700 mb-2">International Fees</h4>
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Fee Amount</label>
                 {feeVariantAuthority(editingCourse) && <PublishedFeeVariants course={editingCourse} id={editingCourse.id}
                   onCourseUpdated={handleFeeCourseUpdated} onRefresh={() => retryCourseQuality(editingCourse.id)} />}
                 <Input type="number" disabled={!!feeVariantAuthority(editingCourse)} value={editingCourse.internationalFee ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, internationalFee: e.target.value ? parseFloat(e.target.value) : null })} />
              </div>
              <div className="flex gap-2">
                <div className="flex-1">
                  <label className="text-xs font-medium text-gray-500 mb-1 block">Currency</label>
                   <Select disabled={!!feeVariantAuthority(editingCourse)} value={editingCourse.currency || ""} onValueChange={(v) => setEditingCourse({ ...editingCourse, currency: v || null })}>
                    <SelectTrigger><SelectValue placeholder="Currency" /></SelectTrigger>
                    <SelectContent>
                      <SelectItem value="AUD">AUD — Australian Dollar</SelectItem>
                      <SelectItem value="USD">USD — US Dollar</SelectItem>
                      <SelectItem value="GBP">GBP — British Pound</SelectItem>
                      <SelectItem value="EUR">EUR — Euro</SelectItem>
                      <SelectItem value="NZD">NZD — New Zealand Dollar</SelectItem>
                      <SelectItem value="CAD">CAD — Canadian Dollar</SelectItem>
                      <SelectItem value="SGD">SGD — Singapore Dollar</SelectItem>
                      <SelectItem value="HKD">HKD — Hong Kong Dollar</SelectItem>
                      <SelectItem value="JPY">JPY — Japanese Yen</SelectItem>
                      <SelectItem value="CNY">CNY — Chinese Yuan</SelectItem>
                      <SelectItem value="INR">INR — Indian Rupee</SelectItem>
                      <SelectItem value="NPR">NPR — Nepalese Rupee</SelectItem>
                      <SelectItem value="MYR">MYR — Malaysian Ringgit</SelectItem>
                      <SelectItem value="AED">AED — UAE Dirham</SelectItem>
                      <SelectItem value="ZAR">ZAR — South African Rand</SelectItem>
                      <SelectItem value="CHF">CHF — Swiss Franc</SelectItem>
                      <SelectItem value="KRW">KRW — South Korean Won</SelectItem>
                      <SelectItem value="THB">THB — Thai Baht</SelectItem>
                      <SelectItem value="IDR">IDR — Indonesian Rupiah</SelectItem>
                      <SelectItem value="PHP">PHP — Philippine Peso</SelectItem>
                      <SelectItem value="VND">VND — Vietnamese Dong</SelectItem>
                      <SelectItem value="BDT">BDT — Bangladeshi Taka</SelectItem>
                      <SelectItem value="LKR">LKR — Sri Lankan Rupee</SelectItem>
                      <SelectItem value="PKR">PKR — Pakistani Rupee</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                <div className="flex-1">
                  <label className="text-xs font-medium text-gray-500 mb-1 block">Fee Term</label>
                   <Select disabled={!!feeVariantAuthority(editingCourse)} value={editingCourse.feeTerm || ""} onValueChange={(v) => setEditingCourse({ ...editingCourse, feeTerm: v || null })}>
                    <SelectTrigger><SelectValue placeholder="Term" /></SelectTrigger>
                    <SelectContent className="w-[24rem] max-w-[calc(100vw-1rem)]">
                      <div className="grid grid-cols-2 gap-x-1">
                        {FEE_TERM_OPTIONS.map(({ value, label }) => (
                          <SelectItem key={value} value={value}>{label}</SelectItem>
                        ))}
                      </div>
                    </SelectContent>
                  </Select>
                </div>
              </div>
              <div className="col-span-2 border-t pt-3">
                <h4 className="text-sm font-semibold text-gray-700 mb-2">English Requirements</h4>
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">IELTS Overall</label>
                <Input type="number" step="0.5" value={editingCourse.ieltsOverall ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, ieltsOverall: e.target.value ? parseFloat(e.target.value) : null })} />
              </div>
              <div className="grid grid-cols-4 gap-2">
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">L</label>
                  <Input type="number" step="0.5" value={editingCourse.ieltsListening ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, ieltsListening: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">R</label>
                  <Input type="number" step="0.5" value={editingCourse.ieltsReading ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, ieltsReading: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">W</label>
                  <Input type="number" step="0.5" value={editingCourse.ieltsWriting ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, ieltsWriting: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">S</label>
                  <Input type="number" step="0.5" value={editingCourse.ieltsSpeaking ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, ieltsSpeaking: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
              </div>
              <div className="col-span-2 border-t pt-3">
                <h4 className="text-sm font-semibold text-orange-600 mb-2">PTE Academic</h4>
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">PTE Overall</label>
                <Input type="number" value={editingCourse.pteOverall ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, pteOverall: e.target.value ? parseFloat(e.target.value) : null })} />
              </div>
              <div className="grid grid-cols-4 gap-2">
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">L</label>
                  <Input type="number" value={editingCourse.pteListening ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, pteListening: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">R</label>
                  <Input type="number" value={editingCourse.pteReading ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, pteReading: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">W</label>
                  <Input type="number" value={editingCourse.pteWriting ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, pteWriting: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">S</label>
                  <Input type="number" value={editingCourse.pteSpeaking ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, pteSpeaking: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
              </div>
              <div className="col-span-2 border-t pt-3">
                <h4 className="text-sm font-semibold text-rose-600 mb-2">TOEFL iBT</h4>
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">TOEFL Overall</label>
                <Input type="number" value={editingCourse.toeflOverall ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, toeflOverall: e.target.value ? parseFloat(e.target.value) : null })} />
              </div>
              <div className="grid grid-cols-4 gap-2">
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">L</label>
                  <Input type="number" value={editingCourse.toeflListening ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, toeflListening: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">R</label>
                  <Input type="number" value={editingCourse.toeflReading ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, toeflReading: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">W</label>
                  <Input type="number" value={editingCourse.toeflWriting ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, toeflWriting: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
                <div>
                  <label className="text-xs font-medium text-gray-500 mb-1 block">S</label>
                  <Input type="number" value={editingCourse.toeflSpeaking ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, toeflSpeaking: e.target.value ? parseFloat(e.target.value) : null })} />
                </div>
              </div>
              <div className="col-span-2 border-t pt-3">
                <h4 className="text-sm font-semibold text-teal-600 mb-2">Cambridge & Duolingo</h4>
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Cambridge CAE Overall</label>
                <Input type="number" value={editingCourse.cambridgeOverall ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, cambridgeOverall: e.target.value ? parseFloat(e.target.value) : null })} />
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Duolingo Overall</label>
                <Input type="number" value={editingCourse.duolingoOverall ?? ""} onChange={(e) => setEditingCourse({ ...editingCourse, duolingoOverall: e.target.value ? parseFloat(e.target.value) : null })} />
              </div>
              <div className="col-span-2 border-t pt-3">
                <h4 className="text-sm font-semibold text-gray-700 mb-2">Other</h4>
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Intake Months (comma-separated)</label>
                <Input
                  value={editingCourse.intakeMonths?.join(", ") || ""}
                  onChange={(e) => setEditingCourse({ ...editingCourse, intakeMonths: e.target.value ? e.target.value.split(",").map(s => s.trim()).filter(Boolean) : null })}
                  placeholder="January, March, July"
                />
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Course Website</label>
                <Input value={editingCourse.courseWebsite || ""} onChange={(e) => setEditingCourse({ ...editingCourse, courseWebsite: e.target.value || null })} />
              </div>
              <div>
                <label className="text-xs font-medium text-gray-500 mb-1 block">Course Location</label>
                <Input value={editingCourse.courseLocation || ""} onChange={(e) => setEditingCourse({ ...editingCourse, courseLocation: e.target.value || null })} />
              </div>
              <div className="col-span-2">
                <label className="text-xs font-medium text-gray-500 mb-1 block">Description</label>
                <Textarea rows={3} value={editingCourse.description || ""} onChange={(e) => setEditingCourse({ ...editingCourse, description: e.target.value || null })} />
              </div>
              <div className="col-span-2">
                <label className="text-xs font-medium text-gray-500 mb-1 block">Other Requirements</label>
                <Textarea rows={2} value={editingCourse.otherRequirement || ""} onChange={(e) => setEditingCourse({ ...editingCourse, otherRequirement: e.target.value || null })} />
              </div>
            </div>
          )}
          {editSaveError && (
            <div role="alert" data-testid="course-save-error" className="rounded-md border border-red-200 bg-red-50 p-3 text-sm text-red-800">
              <strong>{editSaveError.title}</strong> {editSaveError.message} Your edits are still here. Retry saving when ready.
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={requestCloseEditCourse}>Cancel</Button>
            <Button onClick={handleSaveEdit} disabled={editSaving} className="bg-blue-600 hover:bg-blue-700">
              <Save className="w-4 h-4 mr-1" />
              {editSaving ? "Saving…" : editSaveError ? "Retry Save" : "Save Changes"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={confirmDiscardEdit} onOpenChange={setConfirmDiscardEdit}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Discard unsaved course edits?</AlertDialogTitle>
            <AlertDialogDescription>
              Your changes to this course have not been saved. Discard them or keep editing.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep editing</AlertDialogCancel>
            <AlertDialogAction onClick={closeEditCourse} className="bg-red-600 text-white hover:bg-red-700">
              Discard changes
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* ── Scrape History ─────────────────────────────────────────────────── */}
      <div>
        <div className="mb-3 flex flex-wrap items-end gap-3 rounded-xl border bg-gray-50 p-3">
          <div className="min-w-[220px] flex-1">
            <label htmlFor="history-release-filter" className="mb-1 block text-xs font-medium text-gray-600">
              Exact release revision
            </label>
            <Input
              id="history-release-filter"
              value={historyReleaseRevision}
              onChange={(event) => {
                if (!confirmHistoryReportDiscard()) return;
                setHistoryPage(1);
                setHistoryReleaseRevision(event.target.value);
              }}
              placeholder="e.g. abc123def456"
              className="h-8 bg-white text-xs"
            />
          </div>
          <div className="min-w-[220px] flex-1">
            <label className="mb-1 block text-xs font-medium text-gray-600">
              University
            </label>
            <Select
              value={historyUniversityId}
              onValueChange={(value) => {
                if (!confirmHistoryReportDiscard()) return;
                setHistoryPage(1);
                setHistoryUniversityId(value);
              }}
            >
              <SelectTrigger className="h-8 bg-white text-xs">
                <SelectValue placeholder="All universities" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">All universities</SelectItem>
                {(uniData?.data ?? []).map((university) => (
                  <SelectItem key={university.id} value={String(university.id)}>
                    {university.name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <label className="flex h-8 cursor-pointer items-center gap-2 rounded-md border bg-white px-3 text-xs font-medium text-gray-700">
            <input
              type="checkbox"
              checked={historyMixedReleaseOnly}
              onChange={(event) => {
                if (!confirmHistoryReportDiscard()) return;
                setHistoryPage(1);
                setHistoryMixedReleaseOnly(event.target.checked);
              }}
              className="h-4 w-4 accent-orange-600"
            />
            Mixed-release jobs only
          </label>
          {(historyReleaseRevision || historyUniversityId !== "all" || historyMixedReleaseOnly) && (
            <Button
              variant="ghost"
              size="sm"
              className="h-8 text-xs"
              onClick={() => {
                if (!confirmHistoryReportDiscard()) return;
                setHistoryPage(1);
                setHistoryReleaseRevision("");
                setHistoryUniversityId("all");
                setHistoryMixedReleaseOnly(false);
              }}
            >
              Clear filters
            </Button>
          )}
        </div>
        <div className="flex items-center justify-between mb-3 flex-wrap gap-2">
          <div className="flex items-center gap-3">
            <h2 className="text-lg font-semibold">Scrape History</h2>
            {historyTotal > 0 ? (
              <span className="text-xs text-gray-500">
                {((historyPage - 1) * historyPageSize) + 1}–{Math.min(historyPage * historyPageSize, historyTotal)} of {historyTotal}
              </span>
            ) : null}
            {historySelected.size === 2 ? (
              <Button
                size="sm"
                onClick={() => void runCompare()}
                disabled={comparing}
                className="h-7 px-3 text-xs bg-indigo-600 hover:bg-indigo-700 text-white"
              >
                {comparing
                  ? <><Loader2 className="w-3 h-3 mr-1 animate-spin" />Comparing…</>
                  : "⟺ Compare 2 selected"}
              </Button>
            ) : historySelected.size === 1 ? (
              <span className="text-xs text-indigo-600">Select 1 more to compare</span>
            ) : null}
            {historySelected.size > 0 && (
              <button
                onClick={() => { setHistorySelected(new Set()); setCompareResult(null); }}
                className="text-xs text-gray-400 hover:text-gray-600 underline"
              >
                Clear
              </button>
            )}
          </div>
          <div className="flex items-center gap-2">
            <label className="text-xs text-gray-500">Per page:</label>
            <Select
              value={String(historyPageSize)}
              onValueChange={(v) => {
                if (!confirmHistoryReportDiscard()) return;
                setHistoryPage(1); setHistoryPageSize(Number(v) as 10 | 50 | 100);
              }}
            >
              <SelectTrigger className="h-8 w-20 text-xs">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="10">10</SelectItem>
                <SelectItem value="50">50</SelectItem>
                <SelectItem value="100">100</SelectItem>
              </SelectContent>
            </Select>
            <Button
              variant="outline"
              size="sm"
              onClick={() => { if (confirmHistoryReportDiscard()) setHistoryPage((p) => Math.max(1, p - 1)); }}
              disabled={historyPage <= 1 || loadingHistory}
            >
              Prev
            </Button>
            <span className="text-xs text-gray-600 min-w-[60px] text-center">
              Page {historyPage} / {Math.max(1, Math.ceil(historyTotal / historyPageSize))}
            </span>
            <Button
              variant="outline"
              size="sm"
              onClick={() => { if (confirmHistoryReportDiscard()) setHistoryPage((p) => p + 1); }}
              disabled={historyPage * historyPageSize >= historyTotal || loadingHistory}
            >
              Next
            </Button>
            <Button variant="outline" size="sm" onClick={fetchHistory} disabled={loadingHistory}>
              <RefreshCw className={`w-4 h-4 mr-1 ${loadingHistory ? "animate-spin" : ""}`} />
              Refresh
            </Button>
          </div>
        </div>
        {loadingHistory && historyRuns.length === 0 ? (
          <div className="border rounded-xl p-10 text-center text-gray-400">Loading…</div>
        ) : historyRuns.length === 0 ? (
          <div className="border rounded-xl p-10 text-center text-gray-400">
            <Clock className="w-8 h-8 mx-auto mb-2 opacity-40" />
            <p>
              {historyReleaseRevision || historyUniversityId !== "all" || historyMixedReleaseOnly
                ? "No scrape runs match these filters."
                : "No scrape runs yet."}
            </p>
          </div>
        ) : (
          <div className="space-y-2">
            {historyRuns.map((run) => {
              const isExpanded = expandedHistoryId === run.runtimeJobId;
              const releases = Array.from(new Set(
                (run.releaseHistory ?? [])
                  .map((claim) => claim.release)
                  .filter(Boolean),
              ));
              const mixedRelease = releases.length > 1;
              const compactionLostSpeedup =
                (run.htmlCompaction?.attempts ?? 0) >= 10
                && (run.htmlCompaction?.reduction_rate ?? 0) < 0.10;
              const compactionQualityAlert = run.htmlCompactionAlerts?.find(
                (alert) => alert.ruleId === "html_compaction_critical_coverage_regression",
              );
              const unresolvedChallengeTransports = Object.keys(
                run.antiBotChallenges?.unresolved ?? {},
              );
              return (
                <div
                  id={`scrape-history-${run.runtimeJobId}`}
                  key={run.runtimeJobId}
                  className={`border rounded-xl bg-white overflow-hidden transition-shadow ${historySelected.has(run.runtimeJobId) ? "ring-2 ring-indigo-400" : ""}`}
                >
                  <div className="p-3 sm:p-4 space-y-2">
                    {run.releaseWarnings?.map((warning) => (
                      <div
                        key={warning.ruleId}
                        role="alert"
                        className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-orange-300 bg-orange-50 px-3 py-2 text-sm text-orange-900"
                      >
                        <span><strong>Mixed-release warning.</strong> {warning.message}</span>
                        <a className="font-semibold underline" href={warning.jobHref}>
                          View affected job
                        </a>
                      </div>
                    ))}
                    {/* ── Row 1: checkbox + status badge + university name/date ── */}
                    <div className="flex items-center gap-2 min-w-0">
                      <input
                        type="checkbox"
                        checked={historySelected.has(run.runtimeJobId)}
                        onChange={() => toggleHistorySelect(run.runtimeJobId)}
                        disabled={!historySelected.has(run.runtimeJobId) && historySelected.size >= 2}
                        title={historySelected.size >= 2 && !historySelected.has(run.runtimeJobId) ? "Clear a selection first" : "Select to compare"}
                        className="w-4 h-4 shrink-0 accent-indigo-600 cursor-pointer disabled:cursor-not-allowed disabled:opacity-40"
                      />
                      <div className="shrink-0">{historyStatusBadge(run.status, run.errors)}</div>
                      <div className="min-w-0 flex-1">
                        <div className="font-medium text-gray-800 truncate leading-snug">
                          {run.universityName ?? "(unknown university)"}
                        </div>
                        <div className="text-xs text-gray-500 truncate">
                          {formatHistoryDate(run.startedAt)} &bull; {formatHistoryDuration(run.durationMs)}
                          {run.url ? <> &bull; <span className="text-gray-400">{run.url}</span></> : null}
                        </div>
                      </div>
                    </div>

                    {/* ── Row 2: stats + snapshot badge + action buttons ── */}
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 pl-6">
                      {/* Stats group */}
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-gray-600 flex-1 min-w-0">
                        <span>Found: <span className="font-semibold text-gray-800">{run.totalFound ?? 0}</span></span>
                        {run.jobType === "bulk_fix" ? (
                          <span>Updated <span className="font-semibold text-gray-800">{run.updatedExistingCount ?? 0}</span> existing rows</span>
                        ) : (
                          <span>Staged: <span className="font-semibold text-gray-800">{run.stagedCount}</span></span>
                        )}
                        <span>Approved: <span className="font-semibold text-green-700">{run.approvedCount}</span></span>
                        <span>Rejected: <span className="font-semibold text-red-700">{run.rejectedCount}</span></span>
                        {(run.errors ?? 0) > 0 && (
                          <span className="font-semibold text-amber-800">
                            Extraction errors: {run.errors}
                          </span>
                        )}
                        {(run.requeueCount ?? 0) > 0 && (
                          <span
                            title={`Auto-recovered ${run.requeueCount} time${run.requeueCount === 1 ? "" : "s"} by the stale-job reaper`}
                            className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded font-mono ${
                              run.requeueCount >= 3 ? "bg-red-100 text-red-700" : "bg-amber-100 text-amber-700"
                            }`}
                          >
                            ↺ {run.requeueCount}
                          </span>
                        )}
                        <span
                          data-testid="history-release-revision"
                          title={
                            run.releaseHistory?.length
                              ? run.releaseHistory
                                .map((claim) => `Claim ${claim.claim}: ${claim.release} at ${claim.claimedAt}`)
                                .join("\n")
                              : "This job predates release tracking or the worker could not resolve release metadata."
                          }
                          className={`inline-flex min-w-0 max-w-full break-all items-center gap-1 px-1.5 py-0.5 rounded font-mono ${
                            mixedRelease
                              ? "bg-orange-100 text-orange-800"
                              : run.releaseRevision
                                ? "bg-slate-100 text-slate-700"
                                : "bg-gray-100 text-gray-400"
                          }`}
                        >
                          {mixedRelease ? "Mixed releases" : "Release"}: {run.releaseRevision ?? "unknown"}
                        </span>
                        {(run.snapshotCount ?? 0) > 0 ? (
                          <span
                            title={`${run.snapshotCount} snapshot${run.snapshotCount !== 1 ? "s" : ""} saved · Latest: ${run.latestSnapshotAt ? new Date(run.latestSnapshotAt).toISOString().replace("T", " ").slice(0, 16) + " UTC" : "—"}`}
                            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-700 font-medium"
                          >
                            ⬡ {run.snapshotCount} snap{run.snapshotCount !== 1 ? "s" : ""} · Replay ready
                          </span>
                        ) : (
                          <span className="px-1.5 py-0.5 rounded bg-gray-100 text-gray-400 font-medium text-xs">
                            No snapshots
                          </span>
                        )}
                        {run.htmlCompaction?.attempts ? (
                          <span
                            title={`${run.htmlCompaction.accepted}/${run.htmlCompaction.attempts} accepted · ${run.htmlCompaction.fail_open} failed open · ${Math.round(run.htmlCompaction.elapsed_ms)}ms compaction time`}
                            className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded font-medium ${
                              compactionLostSpeedup
                                ? "bg-red-100 text-red-700"
                                : "bg-sky-100 text-sky-700"
                            }`}
                          >
                            HTML −{Math.round(run.htmlCompaction.reduction_rate * 100)}%
                          </span>
                        ) : null}
                        {(run.antiBotChallenges?.rejection_total ?? 0) > 0 ? (
                          <span
                            title={Object.entries(run.antiBotChallenges?.rejections ?? {})
                              .map(([transport, count]) => `${transport}: ${count}`)
                              .join(" · ")}
                            className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded font-medium ${
                              (run.antiBotChallenges?.unresolved_total ?? 0) > 0
                                ? "bg-amber-100 text-amber-800"
                                : "bg-slate-100 text-slate-700"
                            }`}
                          >
                            <ShieldCheck className="h-3 w-3" />
                            Anti-bot {run.antiBotChallenges?.rejection_total}
                          </span>
                        ) : null}
                      </div>

                      {(run.antiBotChallenges?.unresolved_total ?? 0) > 0 ? (
                        <div className="w-full rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900">
                          <strong>Anti-bot pages are blocking this university.</strong>{" "}
                          {run.antiBotChallenges?.unresolved_total} fetch
                          {run.antiBotChallenges?.unresolved_total === 1 ? "" : "es"} remained blocked
                          after all fallbacks. Affected transport
                          {unresolvedChallengeTransports.length === 1 ? "" : "s"}:{" "}
                          {unresolvedChallengeTransports.join(", ")}.
                        </div>
                      ) : null}
                      {run.catalogueGuard ? (
                        <div
                          role="alert"
                          className={`w-full rounded-md border px-3 py-2 text-xs ${
                            run.catalogueGuard.kind === "discovery_filter_collapse"
                              ? "border-red-300 bg-red-50 text-red-900"
                              : "border-amber-300 bg-amber-50 text-amber-900"
                          }`}
                        >
                          <strong>
                            {run.catalogueGuard.kind === "discovery_filter_collapse"
                              ? "Discovery/filter collapse."
                              : "Catalogue below configured floor."}
                          </strong>{" "}
                          Raw candidates: <strong>{run.catalogueGuard.raw_discovered}</strong>
                          {" · "}Extractable URLs: <strong>{run.catalogueGuard.extractable}</strong>
                          {" · "}Staged courses: <strong>{run.catalogueGuard.staged}</strong>
                          {" · "}Configured floor: <strong>{run.catalogueGuard.expected_min_courses}</strong>
                        </div>
                      ) : null}
                      {run.listingPageSummary ? (
                        <div className={`w-full rounded-md border px-3 py-2 text-xs ${
                          run.listingPageSummary.coverage === "complete"
                            ? "border-green-200 bg-green-50 text-green-900"
                            : "border-amber-300 bg-amber-50 text-amber-900"
                        }`}>
                          <strong>Configured listing-page coverage: {run.listingPageSummary.coverage}.</strong>{" "}
                          {run.listingPageSummary.succeeded}/{run.listingPageSummary.configured} scanned
                          {" · "}{run.listingPageSummary.failed} failed
                          {" · "}{run.listingPageSummary.not_attempted} not attempted
                          {" · "}{run.listingPageSummary.retried} retried.
                          <div className="mt-1">
                            {run.listingPageSummary.expected_min_courses
                              ? <>Minimum course-count check: <strong>
                                  {(run.totalFound ?? 0) >= run.listingPageSummary.expected_min_courses
                                    ? "passed" : "below minimum"}
                                </strong> ({run.totalFound ?? 0}/{run.listingPageSummary.expected_min_courses} URLs).
                                {" "}This does not establish full listing-page coverage.</>
                              : "No minimum course count configured. Course count does not establish listing-page coverage."}
                          </div>
                          <details className="mt-2">
                            <summary className="cursor-pointer font-medium">Page-by-page results</summary>
                            <ul className="mt-1 space-y-1">
                              {run.listingPageSummary.pages.map((page, index) => (
                                <li key={`${page.url}-${index}`} className="break-all">
                                  <span className="font-semibold">
                                    {page.status === "succeeded" ? "Scanned" : page.status === "failed" ? "Failed" : "Not attempted"}
                                  </span>
                                  {page.attempts > 1 ? ` · retried (${page.attempts} attempts)` : ` · ${page.attempts} attempt${page.attempts === 1 ? "" : "s"}`}
                                  {page.status === "succeeded" ? ` · +${page.links_added} new links` : ""}
                                  {" · "}<a href={page.url} target="_blank" rel="noopener noreferrer" className="underline">{page.url}</a>
                                </li>
                              ))}
                            </ul>
                            {run.listingPageSummary.omitted > 0 ? (
                              <p className="mt-1 font-medium">{run.listingPageSummary.omitted} additional pages omitted from this bounded report; coverage totals include them.</p>
                            ) : null}
                          </details>
                        </div>
                      ) : null}
                      {compactionLostSpeedup ? (
                        <div className="w-full rounded-md border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-800">
                          <strong>HTML speed optimization is no longer useful.</strong>{" "}
                          Only {Math.round((run.htmlCompaction?.reduction_rate ?? 0) * 100)}% was removed.
                          Open Scraper Configs for this university and set{" "}
                          <code className="font-mono">extraction.html_compaction_enabled: false</code>,
                          then rerun the scrape.
                          <Link
                            href="/settings/scraper-configs"
                            className="ml-2 inline-flex font-semibold underline underline-offset-2"
                          >
                            Open Scraper Configs
                          </Link>
                        </div>
                      ) : null}
                      {compactionQualityAlert ? (
                        <div className="w-full rounded-md border border-red-300 bg-red-50 px-3 py-2 text-xs text-red-900">
                          <strong>HTML compaction quality warning.</strong>{" "}
                          {compactionQualityAlert.message}
                          <Link
                            href="/settings/scraper-configs"
                            className="ml-2 inline-flex font-semibold underline underline-offset-2"
                          >
                            Disable in Scraper Configs
                          </Link>
                        </div>
                      ) : null}

                      {/* Action buttons — wrap onto their own line on small screens */}
                      <div className="flex flex-wrap items-center gap-2 shrink-0">
                        <Button
                          variant={isExpanded && historyView === "logs" ? "default" : "outline"}
                          size="sm"
                          onClick={() => void openHistoryDetail(run.runtimeJobId, "logs")}
                        >
                          View Logs
                        </Button>
                        <Button
                          variant={isExpanded && historyView === "courses" ? "default" : "outline"}
                          size="sm"
                          onClick={() => void openHistoryDetail(run.runtimeJobId, "courses")}
                        >
                          View Courses
                        </Button>
                        <Can permission="scraping.trigger">
                          <Button
                            variant={openHistoryAssistantJobId === run.runtimeJobId ? "default" : "outline"}
                            size="sm"
                            data-testid={`button-history-assistant-${run.runtimeJobId}`}
                            onClick={() => toggleHistoryAssistant(run.runtimeJobId)}
                          >
                            <Bot className="w-3.5 h-3.5 mr-1" />
                            Assistant
                          </Button>
                        </Can>
                        {(run.snapshotCount ?? 0) > 0 && (
                          <>
                            <Button
                              variant="outline"
                              size="sm"
                              className="text-emerald-700 border-emerald-300 hover:bg-emerald-50"
                              onClick={() => void runReplay(run.runtimeJobId)}
                            >
                              <RotateCcw className="w-3.5 h-3.5 mr-1" />
                              Replay from Snapshot
                            </Button>
                            <Can permission="staged.approve">
                              <Button
                                variant="outline"
                                size="sm"
                                disabled={restoringReviewJob === run.runtimeJobId}
                                className="text-indigo-700 border-indigo-300 hover:bg-indigo-50"
                                onClick={() => void restoreMissingReviewRows(run.runtimeJobId)}
                              >
                                {restoringReviewJob === run.runtimeJobId
                                  ? <Loader2 className="w-3.5 h-3.5 mr-1 animate-spin" />
                                  : <Database className="w-3.5 h-3.5 mr-1" />}
                                Restore Review Rows
                              </Button>
                            </Can>
                          </>
                        )}
                      </div>
                    </div>
                  </div>

                  {openHistoryAssistantJobId === run.runtimeJobId && (
                    <div className="border-t bg-slate-50/70 p-3 sm:p-4" data-testid={`history-assistant-panel-${run.runtimeJobId}`}>
                      <ScrapePromptAssistant
                        key={`history-assistant-${run.runtimeJobId}`}
                        jobId={run.runtimeJobId}
                        onChanged={handleAssistantReviewChanged}
                        onReviewJob={handleAssistantOpenReview}
                      />
                    </div>
                  )}

                  {["completed", "completed_with_errors", "stopped", "failed", "failed_degraded"].includes(run.status) && (
                    <>
                      <div className="mx-4">
                        <TargetedRetryAllFilteredNotice
                          diagnostic={run.targetedRetryDiagnostic}
                          diagnosticId={run.runtimeJobId}
                          onReportOfficialUrls={() => setHistoryCourseReportOpenRequests(previous => ({
                            ...previous,
                            [run.runtimeJobId]: (previous[run.runtimeJobId] ?? 0) + 1,
                          }))}
                        />
                      </div>
                      <CourseReport
                        jobId={run.targetedRetryDiagnostic?.source_review_job_id ?? run.runtimeJobId}
                        navigationScope="history"
                        onReview={id => handleReviewReady(id, run.universityName ?? "University", true)}
                        onStarted={() => void fetchHistory()}
                        openRequest={historyCourseReportOpenRequests[run.runtimeJobId] ?? 0}
                      />
                    </>
                  )}
                  {isExpanded && (
                    <div className="border-t bg-gray-50 p-3 sm:p-4">
                      {/* ── Unresolved recovery URLs ─────────────────────────── */}
                      {(() => {
                        const unresolved = historyDetail?.unresolvedCourses ?? [];
                        if (unresolved.length === 0) return null;
                        const selected = selectedUnresolvedUrls[run.runtimeJobId] ?? new Set<string>();
                        const allSelected = selected.size === unresolved.length;
                        return (
                          <div className="mb-3 rounded-lg border border-orange-200 bg-orange-50 px-4 py-3">
                            <div className="flex flex-wrap items-center gap-2 mb-2">
                              <AlertTriangle className="w-4 h-4 text-orange-600 shrink-0" />
                              <span className="text-sm font-semibold text-orange-900">Unresolved course URLs</span>
                              <span className="text-xs text-orange-700">
                                {unresolved.length} still need{unresolved.length === 1 ? "s" : ""} review after recovery
                              </span>
                              <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                className="ml-auto h-7 border-orange-300 bg-white text-orange-800 hover:bg-orange-100"
                                onClick={() => {
                                  setSelectedUnresolvedUrls((prev) => ({
                                    ...prev,
                                    [run.runtimeJobId]: allSelected
                                      ? new Set<string>()
                                      : new Set(unresolved.map((course) => course.url)),
                                  }));
                                }}
                              >
                                {allSelected ? "Clear selection" : "Select all"}
                              </Button>
                              <Button
                                type="button"
                                size="sm"
                                className="h-7 bg-orange-600 text-white hover:bg-orange-700"
                                disabled={selected.size === 0 || retryingUnresolvedJob === run.runtimeJobId}
                                onClick={() => void retrySelectedUnresolvedUrls(run.runtimeJobId)}
                              >
                                {retryingUnresolvedJob === run.runtimeJobId
                                  ? <><Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />Queueing…</>
                                  : <><Play className="mr-1 h-3.5 w-3.5" />Retry selected ({selected.size})</>}
                              </Button>
                            </div>
                            <p className="mb-2 text-xs text-orange-800">
                              This starts a focused job for only the selected URLs. It does not rediscover the university catalogue.
                            </p>
                            <div className="max-h-56 overflow-auto rounded border border-orange-100 bg-white">
                              {unresolved.map((course) => (
                                <label
                                  key={course.url}
                                  className="flex cursor-pointer items-start gap-2 border-b border-orange-50 px-3 py-2 last:border-b-0 hover:bg-orange-50/60"
                                >
                                  <input
                                    type="checkbox"
                                    checked={selected.has(course.url)}
                                    onChange={() => toggleUnresolvedUrl(run.runtimeJobId, course.url)}
                                    className="mt-0.5 h-3.5 w-3.5 shrink-0 accent-orange-600"
                                  />
                                  <span className="min-w-0 text-xs">
                                    <span className="block break-all font-mono text-slate-700">{course.url}</span>
                                    <span className="mt-0.5 block text-orange-800">
                                      Reason: <strong>{course.reason}</strong>
                                      {course.detail ? ` — ${course.detail}` : ""}
                                    </span>
                                    {(course.retryError || course.sourceError) && (
                                      <span className="mt-0.5 block break-words text-slate-500">
                                        {course.retryError || course.sourceError}
                                      </span>
                                    )}
                                  </span>
                                </label>
                              ))}
                            </div>
                          </div>
                        );
                      })()}
                      {/* ── Recovery Summary ─────────────────────────────────── */}
                      {(() => {
                        const rs = recoverySummaries[run.runtimeJobId];
                        if (!rs || rs.coursesWithRecovery === 0) return null;
                        const total = rs.pending + rs.applied + rs.rejected;
                        return (
                          <div className="mb-3 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3">
                            <div className="flex items-center gap-2 mb-2">
                              <Activity className="w-4 h-4 text-amber-600 shrink-0" />
                              <span className="text-sm font-semibold text-amber-800">Recovery Summary</span>
                              <span className="text-xs text-amber-600 ml-auto">
                                {rs.coursesWithRecovery} course{rs.coursesWithRecovery !== 1 ? "s" : ""} with missing fields · {total} field decision{total !== 1 ? "s" : ""}
                              </span>
                            </div>
                            <div className="flex flex-wrap gap-3 text-xs">
                              <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-amber-100 text-amber-800 font-medium">
                                <Clock className="w-3 h-3" />
                                {rs.pending} pending
                                {rs.highConfidencePending > 0 && (
                                  <span className="ml-1 px-1.5 py-0.5 rounded bg-amber-200 text-amber-900 font-semibold">
                                    {rs.highConfidencePending} ≥80% conf
                                  </span>
                                )}
                              </span>
                              <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-green-100 text-green-800 font-medium">
                                <CheckCircle2 className="w-3 h-3" />
                                {rs.applied} applied
                              </span>
                              <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-red-100 text-red-700 font-medium">
                                <XCircle className="w-3 h-3" />
                                {rs.rejected} rejected
                              </span>
                            </div>
                          </div>
                        );
                      })()}
                      {historyDetailLoading ? (
                        <div className="text-center text-gray-400 py-6">Loading details…</div>
                      ) : historyView === "logs" ? (
                        <div>
                          <div className="flex items-center gap-2 mb-2">
                            <Input
                              placeholder="Filter log lines…"
                              value={historyLogFilter}
                              onChange={(e) => setHistoryLogFilter(e.target.value)}
                              className="h-8 text-xs"
                            />
                            <span className="text-xs text-gray-500 whitespace-nowrap">
                              {historyDetail?.logs.length ?? 0} entries
                            </span>
                          </div>
                          <div className="max-h-96 overflow-auto bg-black text-green-200 font-mono text-xs rounded p-3">
                            {(historyDetail?.logs ?? [])
                              .filter((l) => {
                                if (!historyLogFilter) return true;
                                const f = historyLogFilter.toLowerCase();
                                return (
                                  l.event.toLowerCase().includes(f) ||
                                  formatRecoveryDiagnosticMessage(l).toLowerCase().includes(f) ||
                                  String(l.phase ?? "").toLowerCase().includes(f)
                                );
                              })
                              .map((l) =>
                                l.isRequeueEvent ? (
                                  l.exhausted ? (
                                    <div
                                      key={`requeue-exhausted-${String(l.requeueNumber)}`}
                                      className="whitespace-pre-wrap break-words leading-relaxed my-0.5 px-2 py-0.5 rounded bg-red-900/50 text-red-300"
                                    >
                                      <span className="font-bold mr-1">✗</span>
                                      {l.createdAt ? (
                                        <span className="text-red-400 mr-1 text-[10px]">
                                          [{new Date(String(l.createdAt)).toLocaleString(undefined, { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", timeZone: "UTC", timeZoneName: "short" })}]
                                        </span>
                                      ) : null}
                                      {String(l.message)}
                                    </div>
                                  ) : (
                                  <div
                                    key={`requeue-${String(l.requeueNumber)}`}
                                    className="whitespace-pre-wrap break-words leading-relaxed my-0.5 px-2 py-0.5 rounded bg-amber-900/40 text-amber-300"
                                  >
                                    <span className="font-bold mr-1">↺</span>
                                    {l.createdAt ? (
                                      <span className="text-amber-500 mr-1 text-[10px]">
                                        [{new Date(String(l.createdAt)).toLocaleString(undefined, { month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", timeZone: "UTC", timeZoneName: "short" })}]
                                      </span>
                                    ) : null}
                                    {String(l.message)}
                                  </div>
                                  )
                                ) : (
                                  <div key={l.sequence} className="whitespace-pre-wrap break-words leading-relaxed">
                                    <span className="text-gray-500">[{l.event}]</span>
                                    {l.phase ? <span className="text-blue-300"> [{String(l.phase)}]</span> : null}
                                     {formatRecoveryDiagnosticMessage(l) ? <> {formatRecoveryDiagnosticMessage(l)}</> : null}
                                  </div>
                                )
                              )}
                            {(historyDetail?.logs.length ?? 0) === 0 && (
                              <div className="text-gray-500">No log lines recorded.</div>
                            )}
                          </div>
                        </div>
                      ) : (
                        <div>
                          <div className="text-xs text-gray-500 mb-2">
                            {historyDetail?.stagedCourses.length ?? 0} staged courses
                          </div>
                          <div className="max-h-[600px] overflow-auto bg-white">
                            <DatedCatalogueReview
                              courses={historyDetail?.stagedCourses ?? []}
                              readOnly
                            />
                            <ReviewScrapedCoursesTable
                              courses={historyDetail?.stagedCourses ?? []}
                              universityName={run.universityName}
                              readOnly
                              showEvidence
                            />
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}

        {/* ── Comparison Panel ─────────────────────────────────────────────── */}
        {(comparing || compareResult) && (() => {
          const FIELD_LABELS: Record<string, string> = {
            degree_level: "Degree Level", category: "Category", study_mode: "Study Mode",
            duration: "Duration", duration_term: "Duration Unit",
            international_fee: "Intl Fee", fee_term: "Fee Term", currency: "Currency",
            ielts_overall: "IELTS Overall", pte_overall: "PTE Overall",
            toefl_overall: "TOEFL Overall", cambridge_overall: "Cambridge Overall",
            duolingo_overall: "Duolingo Overall",
            course_location: "Location", intake_months: "Intakes",
            academic_level: "Academic Level", academic_score: "Academic Score",
            score_type: "Score Type", academic_country: "Academic Country",
            other_requirement: "Entry Requirement",
            description: "Description", course_website: "Course URL",
          };
          const fmtVal = (v: unknown): string => {
            if (v === null || v === undefined) return "—";
            if (Array.isArray(v)) return v.join(", ") || "—";
            const s = String(v);
            return s.length > 80 ? s.slice(0, 80) + "…" : s;
          };
          const cr = compareResult;
          return (
            <div className="mt-4 border-2 border-indigo-200 rounded-xl bg-indigo-50/40 overflow-hidden">
              {/* Header */}
              <div className="px-4 py-3 bg-indigo-600 text-white flex items-center justify-between gap-3 flex-wrap">
                <span className="font-semibold text-sm">⟺ Version Comparison</span>
                {cr && (
                  <div className="flex gap-3 text-xs opacity-90">
                    <span className="bg-white/20 rounded px-2 py-0.5">{cr.changed_count} changed</span>
                    <span className="bg-white/20 rounded px-2 py-0.5">{cr.unchanged_count} unchanged</span>
                    {cr.only_in_a.length > 0 && <span className="bg-white/20 rounded px-2 py-0.5">+{cr.only_in_a.length} only in A</span>}
                    {cr.only_in_b.length > 0 && <span className="bg-white/20 rounded px-2 py-0.5">+{cr.only_in_b.length} only in B</span>}
                  </div>
                )}
                <button
                  onClick={() => { setCompareResult(null); setHistorySelected(new Set()); }}
                  className="text-white/80 hover:text-white text-lg leading-none"
                >×</button>
              </div>

              {comparing ? (
                <div className="p-8 text-center text-indigo-600 flex items-center justify-center gap-2">
                  <Loader2 className="w-5 h-5 animate-spin" /> Comparing runs…
                </div>
              ) : cr ? (
                <div className="p-4 space-y-4">
                  {/* Version A / B metadata cards + restore buttons */}
                  {!cr.same_university && (
                    <div className="text-xs text-amber-700 bg-amber-50 border border-amber-200 rounded px-3 py-2">
                      ⚠ These runs are from different universities — comparison may mix unrelated courses.
                    </div>
                  )}
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                    {([["A", cr.run_a], ["B", cr.run_b]] as const).map(([label, run]) => (
                      <div key={label} className="bg-white border rounded-lg p-3 space-y-2">
                        <div className="flex items-center justify-between gap-2">
                          <div className="flex items-center gap-2">
                            <span className={`text-xs font-bold px-2 py-0.5 rounded ${label === "A" ? "bg-indigo-100 text-indigo-700" : "bg-purple-100 text-purple-700"}`}>
                              Version {label}
                            </span>
                            <span className="text-sm font-semibold text-gray-800 truncate">{run.universityName ?? "(unknown)"}</span>
                          </div>
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={restoring === run.runtimeJobId}
                            onClick={() => {
                              if (window.confirm(`Restore ${run.approved} course(s) from Version ${label} (${run.universityName})?\n\nThis will overwrite the current live data for these courses.`)) {
                                void restoreVersion(run.runtimeJobId);
                              }
                            }}
                            className="text-xs h-7 shrink-0 border-orange-300 text-orange-700 hover:bg-orange-50"
                          >
                            {restoring === run.runtimeJobId
                              ? <><Loader2 className="w-3 h-3 mr-1 animate-spin" />Restoring…</>
                              : `↩ Restore to ${label}`}
                          </Button>
                        </div>
                        <div className="text-xs text-gray-500 space-y-0.5">
                          <div>{run.startedAt ? new Date(run.startedAt).toLocaleString() : "—"}</div>
                          <div className="flex gap-3">
                            <span>Found: <strong>{run.totalFound}</strong></span>
                            <span>Staged: <strong>{run.staged}</strong></span>
                            <span>Approved: <strong className="text-green-700">{run.approved}</strong></span>
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>

                  {/* Changed courses table */}
                  {cr.changed_count > 0 && (
                    <div>
                      <h4 className="text-xs font-semibold text-gray-600 uppercase tracking-wide mb-2">
                        {cr.changed_count} course{cr.changed_count === 1 ? "" : "s"} with differences
                      </h4>
                      <div className="max-h-[480px] overflow-auto rounded-lg border bg-white">
                        <table className="w-full text-xs min-w-[600px]">
                          <thead className="sticky top-0 bg-gray-50 border-b z-10">
                            <tr>
                              <th className="text-left p-2 font-semibold text-gray-600 w-48">Course</th>
                              <th className="text-left p-2 font-semibold text-gray-600 w-28">Field</th>
                              <th className="text-left p-2 font-semibold text-indigo-600">Version A</th>
                              <th className="text-left p-2 font-semibold text-purple-600">Version B</th>
                            </tr>
                          </thead>
                          <tbody className="divide-y">
                            {cr.matched.filter(m => m.has_diff).map((m) =>
                              Object.entries(m.diffs).map(([field, diff], fi) => (
                                <tr key={`${m.course_name}-${field}`} className="hover:bg-indigo-50/30">
                                  <td className="p-2 align-top">
                                    {fi === 0 ? (
                                      <span className="font-medium text-gray-800 line-clamp-2">{m.course_name}</span>
                                    ) : null}
                                  </td>
                                  <td className="p-2 align-top text-gray-500">
                                    {FIELD_LABELS[field] ?? field}
                                  </td>
                                  <td className="p-2 align-top">
                                    <span className={`font-mono ${diff.a !== null && diff.a !== undefined ? "text-indigo-700" : "text-gray-300"}`}>
                                      {fmtVal(diff.a)}
                                    </span>
                                  </td>
                                  <td className="p-2 align-top">
                                    <span className={`font-mono ${diff.b !== null && diff.b !== undefined ? "text-purple-700" : "text-gray-300"}`}>
                                      {fmtVal(diff.b)}
                                    </span>
                                  </td>
                                </tr>
                              ))
                            )}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  )}

                  {/* Courses only in A / only in B */}
                  {(cr.only_in_a.length > 0 || cr.only_in_b.length > 0) && (
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-xs">
                      {cr.only_in_a.length > 0 && (
                        <div>
                          <p className="font-semibold text-indigo-700 mb-1">Only in Version A ({cr.only_in_a.length})</p>
                          <div className="max-h-32 overflow-auto space-y-0.5">
                            {cr.only_in_a.map(n => <div key={n} className="text-gray-600 truncate">{n}</div>)}
                          </div>
                        </div>
                      )}
                      {cr.only_in_b.length > 0 && (
                        <div>
                          <p className="font-semibold text-purple-700 mb-1">Only in Version B ({cr.only_in_b.length})</p>
                          <div className="max-h-32 overflow-auto space-y-0.5">
                            {cr.only_in_b.map(n => <div key={n} className="text-gray-600 truncate">{n}</div>)}
                          </div>
                        </div>
                      )}
                    </div>
                  )}

                  {cr.changed_count === 0 && cr.only_in_a.length === 0 && cr.only_in_b.length === 0 && (
                    <div className="text-center py-6 text-gray-500">
                      <p className="text-2xl mb-1">✓</p>
                      <p className="text-sm">No differences found — both runs produced identical course data.</p>
                    </div>
                  )}
                </div>
              ) : null}
            </div>
          );
        })()}
      </div>

      <div>
        <div className="flex items-center justify-between mb-3 gap-2 flex-wrap">
          <h2 className="text-lg font-semibold">University Coverage</h2>
          <div className="flex items-center gap-2 text-sm text-gray-500">
            <span>{uniStats.length} universities</span>
            <span>·</span>
            <span>Show</span>
            <select
              className="border rounded px-2 py-1 text-sm text-gray-700 bg-white"
              value={uniCoveragePageSize}
              onChange={(e) => {
                setUniCoveragePageSize(Number(e.target.value));
                setUniCoveragePage(1);
              }}
            >
              {[10, 25, 50, 100].map((n) => (
                <option key={n} value={n}>{n}</option>
              ))}
            </select>
            <span>per page</span>
          </div>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
          {uniStats.slice((uniCoveragePage - 1) * uniCoveragePageSize, uniCoveragePage * uniCoveragePageSize).map((u) => (
            <Link key={u.id} href={`/universities/${u.id}`}>
              <div className="border rounded-xl p-4 hover:shadow-md transition-shadow cursor-pointer bg-white">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <p className="font-semibold text-gray-800 truncate">{u.name}</p>
                    <p className="text-sm text-gray-500">{u.city}, {u.country}</p>
                  </div>
                  <div className="text-right shrink-0">
                    <div className="text-xl font-bold text-blue-600">{u.courseCount}</div>
                    <div className="text-xs text-gray-400">courses</div>
                  </div>
                </div>
                <div className="mt-3 h-1.5 bg-gray-100 rounded-full overflow-hidden">
                  <div
                    className="h-full bg-blue-500 rounded-full transition-all"
                    style={{ width: `${Math.min((u.courseCount / 400) * 100, 100)}%` }}
                  />
                </div>
              </div>
            </Link>
          ))}
        </div>
        {uniStats.length > uniCoveragePageSize && (() => {
          const totalPages = Math.ceil(uniStats.length / uniCoveragePageSize);
          const startItem = (uniCoveragePage - 1) * uniCoveragePageSize + 1;
          const endItem = Math.min(uniCoveragePage * uniCoveragePageSize, uniStats.length);
          const pageWindow: number[] = [];
          for (let p = Math.max(1, uniCoveragePage - 2); p <= Math.min(totalPages, uniCoveragePage + 2); p++) {
            pageWindow.push(p);
          }
          return (
            <div className="flex items-center justify-between mt-4 text-sm text-gray-500 flex-wrap gap-2">
              <span>Showing {startItem}–{endItem} of {uniStats.length} universities</span>
              <div className="flex items-center gap-1">
                <button
                  className="px-2 py-1 rounded border bg-white hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed"
                  onClick={() => setUniCoveragePage(1)}
                  disabled={uniCoveragePage === 1}
                >«</button>
                <button
                  className="px-2 py-1 rounded border bg-white hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed"
                  onClick={() => setUniCoveragePage(p => Math.max(1, p - 1))}
                  disabled={uniCoveragePage === 1}
                >‹</button>
                {pageWindow[0] > 1 && <span className="px-1">…</span>}
                {pageWindow.map((p) => (
                  <button
                    key={p}
                    className={`px-2.5 py-1 rounded border ${p === uniCoveragePage ? "bg-blue-600 text-white border-blue-600 font-semibold" : "bg-white hover:bg-gray-50"}`}
                    onClick={() => setUniCoveragePage(p)}
                  >{p}</button>
                ))}
                {pageWindow[pageWindow.length - 1] < totalPages && <span className="px-1">…</span>}
                <button
                  className="px-2 py-1 rounded border bg-white hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed"
                  onClick={() => setUniCoveragePage(p => Math.min(totalPages, p + 1))}
                  disabled={uniCoveragePage === totalPages}
                >›</button>
                <button
                  className="px-2 py-1 rounded border bg-white hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed"
                  onClick={() => setUniCoveragePage(totalPages)}
                  disabled={uniCoveragePage === totalPages}
                >»</button>
              </div>
            </div>
          );
        })()}
      </div>

      <div>
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-lg font-semibold">Import History</h2>
          <Button variant="outline" size="sm" onClick={fetchJobs} disabled={loadingJobs}>
            <RefreshCw className={`w-4 h-4 mr-1 ${loadingJobs ? "animate-spin" : ""}`} />
            Refresh
          </Button>
        </div>

        {jobs.length === 0 ? (
          <div className="border rounded-xl p-10 text-center text-gray-400">
            <Clock className="w-8 h-8 mx-auto mb-2 opacity-40" />
            <p>No import jobs yet.</p>
            <p className="text-sm mt-1">Use <Link href="/bulk" className="text-blue-500 underline">Bulk Upload</Link> or the AI Scraper above.</p>
          </div>
        ) : (() => {
          const importTotalPages = Math.max(1, Math.ceil(jobs.length / importPageSize));
          const importSafePage = Math.min(importPage, importTotalPages);
          const pagedJobs = jobs.slice((importSafePage - 1) * importPageSize, importSafePage * importPageSize);
          const importPageWindow = Array.from({ length: importTotalPages }, (_, i) => i + 1)
            .filter(p => p === 1 || p === importTotalPages || Math.abs(p - importSafePage) <= 1);
          return (
            <div className="border rounded-xl overflow-hidden">
              <table className="w-full text-sm">
                <thead className="bg-gray-50 border-b">
                  <tr>
                    <th className="text-left p-3 font-medium text-gray-600">University</th>
                    <th className="text-left p-3 font-medium text-gray-600">File</th>
                    <th className="text-center p-3 font-medium text-gray-600">Status</th>
                    <th className="text-center p-3 font-medium text-gray-600">Imported</th>
                    <th className="text-center p-3 font-medium text-gray-600">Skipped</th>
                    <th className="text-left p-3 font-medium text-gray-600">Date</th>
                  </tr>
                </thead>
                <tbody className="divide-y">
                  {pagedJobs.map((job) => (
                    <tr key={job.id} className="hover:bg-gray-50">
                      <td className="p-3 font-medium text-gray-800">{job.universityName}</td>
                      <td className="p-3 text-gray-500 text-xs max-w-[180px] truncate">{job.fileName}</td>
                      <td className="p-3 text-center">{statusBadge(job.status)}</td>
                      <td className="p-3 text-center">
                        {job.importedRows != null ? (
                          <span className="font-semibold text-green-600">{job.importedRows}</span>
                        ) : "\u2014"}
                      </td>
                      <td className="p-3 text-center">
                        {job.skippedRows != null ? (
                          <span className="text-amber-600">{job.skippedRows}</span>
                        ) : "\u2014"}
                      </td>
                      <td className="p-3 text-gray-400 text-xs whitespace-nowrap">{fmtDate(job.createdAt)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {/* Pagination footer */}
              <div className="flex flex-col sm:flex-row sm:items-center gap-3 px-4 py-2.5 border-t bg-gray-50/60 text-xs text-gray-500">
                <span>
                  {(importSafePage - 1) * importPageSize + 1}–{Math.min(importSafePage * importPageSize, jobs.length)} of {jobs.length} records
                </span>
                <div className="flex-1" />
                {/* Page-size selector */}
                <div className="flex items-center gap-1.5">
                  <span className="text-gray-400">Rows per page:</span>
                  {([10, 25, 50, 100] as const).map(n => (
                    <button
                      key={n}
                      onClick={() => { setImportPageSize(n); setImportPage(1); }}
                      className={`px-2 py-0.5 rounded text-xs font-medium transition-colors ${importPageSize === n ? "bg-blue-600 text-white" : "text-gray-500 hover:bg-gray-100"}`}
                    >{n}</button>
                  ))}
                </div>
                {/* Prev / page numbers / next */}
                {importTotalPages > 1 && (
                  <div className="flex items-center gap-1">
                    <button
                      className="px-2 py-0.5 rounded border bg-white hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed"
                      onClick={() => setImportPage(1)}
                      disabled={importSafePage === 1}
                    >«</button>
                    <button
                      className="px-2 py-0.5 rounded border bg-white hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed"
                      onClick={() => setImportPage(p => Math.max(1, p - 1))}
                      disabled={importSafePage === 1}
                    >‹</button>
                    {importPageWindow[0] > 1 && <span className="px-1">…</span>}
                    {importPageWindow.map((p) => (
                      <button
                        key={p}
                        className={`px-2.5 py-0.5 rounded border ${p === importSafePage ? "bg-blue-600 text-white border-blue-600 font-semibold" : "bg-white hover:bg-gray-50"}`}
                        onClick={() => setImportPage(p)}
                      >{p}</button>
                    ))}
                    {importPageWindow[importPageWindow.length - 1] < importTotalPages && <span className="px-1">…</span>}
                    <button
                      className="px-2 py-0.5 rounded border bg-white hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed"
                      onClick={() => setImportPage(p => Math.min(importTotalPages, p + 1))}
                      disabled={importSafePage === importTotalPages}
                    >›</button>
                    <button
                      className="px-2 py-0.5 rounded border bg-white hover:bg-gray-50 disabled:opacity-40 disabled:cursor-not-allowed"
                      onClick={() => setImportPage(importTotalPages)}
                      disabled={importSafePage === importTotalPages}
                    >»</button>
                  </div>
                )}
              </div>
            </div>
          );
        })()}
      </div>

      {/* ── Replay from Snapshot Dialog ────────────────────────────────────── */}
      <Dialog open={replayDialogOpen} onOpenChange={(o) => { if (!replayCommitting) setReplayDialogOpen(o); }}>
        <DialogContent className="max-w-4xl max-h-[90vh] flex flex-col">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <RotateCcw className="w-4 h-4 text-emerald-600" />
              Replay from Snapshot
              {replayCourseUrl && (
                <span className="text-sm font-normal text-muted-foreground">— single course</span>
              )}
            </DialogTitle>
            {replayTargetJobId && (
              <p className="text-xs text-muted-foreground font-mono mt-0.5 truncate">{replayTargetJobId}</p>
            )}
          </DialogHeader>

          <div className="flex-1 overflow-y-auto space-y-4 pr-1 mt-2">
            {/* Loading + live log stream */}
            {replayLoading && (
              <div className="flex flex-col gap-3">
                <div className="flex items-center gap-2 px-1">
                  <RotateCcw className="w-4 h-4 animate-spin text-emerald-600 shrink-0" />
                  <p className="text-sm text-muted-foreground font-medium">Re-extracting from stored snapshots…</p>
                  <span className="ml-auto text-xs tabular-nums text-gray-400 font-mono shrink-0">
                    {replayElapsed}s
                  </span>
                </div>
                {replayLogs.length === 0 ? (
                  <p className="text-xs text-gray-400 px-1">This runs the full extraction pipeline without hitting the university website.</p>
                ) : (
                  <div className="bg-gray-950 rounded-lg border border-gray-800 p-3 max-h-72 overflow-y-auto font-mono text-xs space-y-0.5">
                    {replayLogs.map((entry, i) => {
                      const color = entry.event === "warn" ? "text-amber-400"
                        : entry.event === "progress" ? "text-emerald-400"
                        : "text-gray-300";
                      return (
                        <p key={i} className={color}>
                          {entry.event === "progress" && entry.total
                            ? <span className="text-gray-500 mr-1">[{entry.current}/{entry.total}]</span>
                            : null}
                          {entry.message}
                        </p>
                      );
                    })}
                    <div ref={replayLogEndRef} />
                  </div>
                )}
              </div>
            )}

            {/* Error */}
            {replayError && !replayLoading && (
              <div className="text-sm text-red-600 bg-red-50 border border-red-200 rounded-lg p-3 flex items-start gap-2">
                <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                {replayError}
              </div>
            )}

            {/* Result */}
            {replayResult && !replayLoading && (() => {
              const FIELD_LABELS: Record<string, string> = {
                course_name: "Course Name", degree_level: "Degree Level",
                international_fee: "Fee (Intl)", study_mode: "Study Mode",
                course_location: "Location", duration: "Duration",
                intake_months: "Intakes", ielts_overall: "IELTS Overall",
                ielts_reading: "IELTS Reading", ielts_writing: "IELTS Writing",
                ielts_speaking: "IELTS Speaking", ielts_listening: "IELTS Listening",
                pte_overall: "PTE Overall", academic_level: "Academic Level",
                academic_score: "Academic Score", other_requirement: "Entry Req.",
                description: "Description", category: "Category",
              };
              const snapTypeBadge = (t: string) => {
                const styles: Record<string, string> = {
                  html: "bg-blue-100 text-blue-700",
                  json: "bg-green-100 text-green-700",
                  repair: "bg-yellow-100 text-yellow-700",
                };
                return (
                  <span className={`px-1.5 py-0.5 rounded text-xs font-medium ${styles[t] ?? "bg-gray-100 text-gray-600"}`}>
                    {t}
                  </span>
                );
              };
              return (
                <>
                  {/* Summary counts */}
                  <div className="grid grid-cols-4 gap-2">
                    {[
                      { label: "Replayed", value: replayResult.replayed, cls: "text-gray-800", bg: "" },
                      { label: "Changed", value: replayResult.changed, cls: "text-amber-700", bg: "bg-amber-50 border-amber-200" },
                      { label: "Unchanged", value: replayResult.unchanged, cls: "text-green-700", bg: "bg-green-50 border-green-200" },
                      { label: "Errors", value: replayResult.errors, cls: "text-red-700", bg: "bg-red-50 border-red-200" },
                    ].map(({ label, value, cls, bg }) => (
                      <div key={label} className={`text-center border rounded-lg p-3 ${bg}`}>
                        <div className={`text-2xl font-bold ${cls}`}>{value}</div>
                        <div className="text-xs text-muted-foreground mt-0.5">{label}</div>
                      </div>
                    ))}
                  </div>

                  {/* Committed confirmation */}
                  {replayResult.commit && replayResult.changed > 0 && (
                    <div className="flex items-center gap-2 p-3 bg-green-50 border border-green-200 rounded-lg text-sm text-green-700">
                      <CheckCircle2 className="w-4 h-4 shrink-0" />
                      <span>
                        <strong>{replayResult.changed}</strong> course{replayResult.changed !== 1 ? "s" : ""} updated in staged_courses. Changes will appear when you refresh the review table.
                      </span>
                    </div>
                  )}

                  {/* Changed courses */}
                  {replayResult.diffs.length > 0 ? (
                    <div className="space-y-2">
                      <h3 className="text-sm font-semibold text-gray-700 flex items-center gap-2">
                        <span className="inline-flex items-center justify-center w-5 h-5 rounded-full bg-amber-100 text-amber-700 text-xs font-bold">{replayResult.diffs.length}</span>
                        Changed courses
                      </h3>
                      {replayResult.diffs.map((diff, i) => (
                        <div key={i} className="border rounded-lg overflow-hidden">
                          <div className="bg-amber-50 px-3 py-2 flex items-start justify-between gap-2">
                            <div className="min-w-0">
                              <p className="text-sm font-medium text-gray-800">{diff.new_name || "(unnamed)"}</p>
                              <p className="text-xs text-muted-foreground truncate">{diff.url}</p>
                            </div>
                            <div className="flex items-center gap-1.5 shrink-0 text-xs text-gray-400">
                              {diff.snapshot_type && snapTypeBadge(diff.snapshot_type)}
                              {diff.fetched_at && (
                                <span title="Snapshot captured at">{new Date(diff.fetched_at).toLocaleDateString()}</span>
                              )}
                              {diff.scraper_commit && (
                                <span className="font-mono opacity-60">@{diff.scraper_commit.slice(0, 7)}</span>
                              )}
                            </div>
                          </div>
                          <table className="w-full text-xs">
                            <thead>
                              <tr className="bg-gray-50 border-b">
                                <th className="text-left px-3 py-1.5 font-medium text-gray-500 w-36">Field</th>
                                <th className="text-left px-3 py-1.5 font-medium text-red-600 w-1/2">Old</th>
                                <th className="text-left px-3 py-1.5 font-medium text-green-700">New</th>
                              </tr>
                            </thead>
                            <tbody>
                              {Object.entries(diff.changes).map(([field, change]) => (
                                <tr key={field} className="border-b last:border-0">
                                  <td className="px-3 py-1.5 font-medium text-gray-600 whitespace-nowrap">
                                    {FIELD_LABELS[field] ?? field}
                                  </td>
                                  <td className="px-3 py-1.5 text-red-700 bg-red-50/30 font-mono break-all">
                                    {change.old !== null && change.old !== undefined ? String(change.old) : <span className="text-gray-400 italic">empty</span>}
                                  </td>
                                  <td className="px-3 py-1.5 text-green-700 bg-green-50/30 font-mono break-all">
                                    {change.new !== null && change.new !== undefined ? String(change.new) : <span className="text-gray-400 italic">empty</span>}
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      ))}
                    </div>
                  ) : replayResult.replayed > 0 ? (
                    <div className="text-sm text-green-700 bg-green-50 border border-green-200 rounded-lg p-4 flex items-center gap-2">
                      <CheckCircle2 className="w-4 h-4 shrink-0" />
                      No field changes detected — the current extractors produce the same results as the original scrape.
                    </div>
                  ) : (
                    <div className="text-sm text-muted-foreground bg-gray-50 border rounded-lg p-4 text-center">
                      <p className="font-medium">No replayable snapshots found</p>
                      <p className="text-xs mt-1 text-gray-400">
                        {replayCourseUrl
                          ? "No HTML or JSON snapshot was saved for this course URL."
                          : "This job has no HTML or JSON snapshots. Only ai_prompt and pdf types are stored — those are not used for re-extraction."}
                      </p>
                    </div>
                  )}
                </>
              );
            })()}
          </div>

          <DialogFooter className="mt-3 pt-3 border-t flex-wrap gap-2">
            {replayResult && !replayResult.commit && replayResult.changed > 0 && !replayError && (
              <Button
                onClick={() => void commitReplay()}
                disabled={replayCommitting}
                className="bg-emerald-600 hover:bg-emerald-700 text-white"
              >
                {replayCommitting
                  ? <><Loader2 className="w-4 h-4 mr-1.5 animate-spin" />Committing…</>
                  : <><Check className="w-4 h-4 mr-1.5" />Commit Replay ({replayResult.changed} course{replayResult.changed !== 1 ? "s" : ""})</>
                }
              </Button>
            )}
            <Button
              variant="outline"
              onClick={() => setReplayDialogOpen(false)}
              disabled={replayCommitting}
            >
              {replayResult?.commit ? "Done" : "Close"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* ── Raw Snapshot Source Dialog ─────────────────────────────────────── */}
      <Dialog open={!!sourceDialogCourse} onOpenChange={(o) => { if (!o) closeSourceDialog(); }}>
        <DialogContent className="max-w-3xl max-h-[85vh] flex flex-col">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Database className="w-4 h-4 text-purple-600" />
              Raw Scrape Snapshots
              {sourceDialogCourse && (
                <span className="font-normal text-muted-foreground text-sm truncate max-w-xs">
                  — {sourceDialogCourse.courseName}
                </span>
              )}
            </DialogTitle>
            {sourceDialogCourse?.courseWebsite && (
              <p className="text-xs text-muted-foreground truncate mt-0.5">
                {sourceDialogCourse.courseWebsite}
              </p>
            )}
          </DialogHeader>

          <div className="flex-1 overflow-y-auto pr-1 space-y-3 mt-2">
            {courseSnapsLoading && (
              <div className="flex items-center gap-2 text-sm text-muted-foreground py-6 justify-center">
                <Loader2 className="w-4 h-4 animate-spin" />
                Loading snapshots…
              </div>
            )}

            {courseSnapsError && !courseSnapsLoading && (
              <div className="text-sm text-red-600 bg-red-50 border border-red-200 rounded p-3">
                {courseSnapsError}
              </div>
            )}

            {!courseSnapsLoading && !courseSnapsError && courseSnaps.length === 0 && (
              <div className="text-sm text-muted-foreground text-center py-8">
                <Database className="w-8 h-8 mx-auto mb-2 text-gray-300" />
                No snapshots found for this course.
                {!sourceDialogCourse?.courseWebsite && (
                  <p className="mt-1 text-xs">Course has no URL recorded.</p>
                )}
              </div>
            )}

            {courseSnaps.map((snap) => {
              const typeColors: Record<string, string> = {
                html: "bg-blue-100 text-blue-700 border-blue-200",
                ai_prompt: "bg-purple-100 text-purple-700 border-purple-200",
                json: "bg-green-100 text-green-700 border-green-200",
                pdf: "bg-orange-100 text-orange-700 border-orange-200",
                repair: "bg-yellow-100 text-yellow-700 border-yellow-200",
                failed: "bg-red-100 text-red-700 border-red-200",
              };
              const typeColor = typeColors[snap.snapshot_type] ?? "bg-gray-100 text-gray-700 border-gray-200";
              const sizeKb = snap.content_length ? (snap.content_length / 1024).toFixed(1) : null;
              const dateStr = snap.fetched_at ? new Date(snap.fetched_at).toLocaleString() : null;
              const meta = snap.original_extraction ?? {};
              const isAiPrompt = snap.snapshot_type === "ai_prompt";
              const textLoaded = snap.id in promptTexts;
              const textLoading = promptTextsLoading[snap.id] ?? false;

              return (
                <div key={snap.id} className="border rounded-lg p-3 space-y-2">
                  <div className="flex items-start justify-between gap-2">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className={`text-xs font-semibold px-2 py-0.5 rounded border ${typeColor}`}>
                        {snap.snapshot_type}
                      </span>
                      {snap.fetch_method && (
                        <span className="text-xs text-muted-foreground">{snap.fetch_method}</span>
                      )}
                      {sizeKb && (
                        <span className="text-xs text-muted-foreground">{sizeKb} KB</span>
                      )}
                      {dateStr && (
                        <span className="text-xs text-muted-foreground">{dateStr}</span>
                      )}
                      {snap.scraper_commit && (
                        <span className="text-xs font-mono text-gray-400">commit {snap.scraper_commit}</span>
                      )}
                    </div>
                    <div className="flex gap-1 shrink-0">
                      {snap.has_text && (
                        <Button
                          size="sm"
                          variant="outline"
                          className="h-7 text-xs px-2"
                          onClick={() => { if (!textLoaded && !textLoading) loadSnapshotText(snap.id); }}
                          disabled={textLoading}
                        >
                          {textLoading
                            ? <Loader2 className="w-3 h-3 animate-spin" />
                            : <Eye className="w-3 h-3 mr-1" />}
                          {textLoaded ? "Loaded" : "View text"}
                        </Button>
                      )}
                      {snap.download_url && (
                        <a href={snap.download_url} target="_blank" rel="noopener noreferrer">
                          <Button size="sm" variant="outline" className="h-7 text-xs px-2">
                            <Download className="w-3 h-3 mr-1" />
                            Download
                          </Button>
                        </a>
                      )}
                    </div>
                  </div>

                  {Object.keys(meta).length > 0 && (
                    <div className="text-xs text-muted-foreground flex gap-3">
                      {Object.entries(meta).map(([k, v]) => (
                        <span key={k}><span className="font-medium">{k}:</span> {String(v)}</span>
                      ))}
                    </div>
                  )}

                  {textLoaded && promptTexts[snap.id] !== null && (
                    <div className="mt-2">
                      <div className="flex items-center justify-between mb-1">
                        <span className="text-xs font-medium text-muted-foreground uppercase tracking-wide">
                          {isAiPrompt ? "Gemini Prompt Text" : "Page Source"}
                        </span>
                        <Button
                          size="sm"
                          variant="ghost"
                          className="h-5 text-[10px] px-1 text-muted-foreground"
                          onClick={() => setPromptTexts(prev => { const n = { ...prev }; delete n[snap.id]; return n; })}
                        >
                          Hide
                        </Button>
                      </div>
                      <pre className="bg-gray-950 text-green-300 text-xs p-3 rounded overflow-auto max-h-72 whitespace-pre-wrap break-words font-mono leading-relaxed">
                        {promptTexts[snap.id]}
                      </pre>
                    </div>
                  )}
                </div>
              );
            })}

            {/* ── Inline Replay Panel ──────────────────────────────────────────── */}
            {(sdReplayLoading || sdReplayResult !== null || sdReplayError !== null) && (
              <div className="mt-2 pt-4 border-t border-dashed border-emerald-200">
                <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide mb-3 flex items-center gap-1.5">
                  <RotateCcw className="w-3.5 h-3.5 text-emerald-600" />
                  Re-extraction result
                </p>

                {sdReplayLoading && (
                  <div className="flex items-center gap-2 text-sm text-muted-foreground py-8 justify-center">
                    <RotateCcw className="w-5 h-5 animate-spin text-emerald-600" />
                    <span>Running extractors on stored snapshot…</span>
                  </div>
                )}

                {sdReplayError && !sdReplayLoading && (
                  <div className="text-sm text-red-600 bg-red-50 border border-red-200 rounded-lg p-3 flex items-start gap-2">
                    <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                    {sdReplayError}
                  </div>
                )}

                {sdReplayResult && !sdReplayLoading && sdReplayResult.replayed === 0 && (
                  <div className="text-sm text-muted-foreground bg-gray-50 border rounded-lg p-4 text-center">
                    <p className="font-medium">No replayable snapshot found for this course</p>
                    <p className="text-xs mt-1 text-gray-400">Only ai_prompt/pdf snapshots exist — those are not used for re-extraction.</p>
                  </div>
                )}

                {sdReplayResult && !sdReplayLoading && sdReplayResult.replayed > 0 && sdReplayResult.changed === 0 && !sdReplayResult.commit && (
                  <div className="text-sm text-green-700 bg-green-50 border border-green-200 rounded-lg p-3 flex items-center gap-2">
                    <CheckCircle2 className="w-4 h-4 shrink-0" />
                    No changes — extractors produce the same result as the original scrape.
                  </div>
                )}

                {sdReplayResult?.commit && (
                  <div className="flex items-center gap-2 p-3 bg-green-50 border border-green-200 rounded-lg text-sm text-green-700">
                    <CheckCircle2 className="w-4 h-4 shrink-0" />
                    Replay applied — staged_courses updated. Refresh the review table to see the new values.
                  </div>
                )}

                {sdReplayResult && !sdReplayLoading && sdReplayResult.diffs.length > 0 && !sdReplayResult.commit && (() => {
                  const diff = sdReplayResult.diffs[0];
                  const FIELD_LABELS: Record<string, string> = {
                    course_name: "Course Name", degree_level: "Degree Level",
                    duration: "Duration", international_fee: "Intl. Fee",
                    intake_months: "Intakes", course_location: "Location",
                    ielts_overall: "IELTS Overall", pte_overall: "PTE Overall",
                    cricos_code: "CRICOS", study_mode: "Study Mode",
                    other_requirement: "Entry Req.", academic_level: "Academic Level",
                    academic_score: "Academic Score",
                    ielts_reading: "IELTS Reading", ielts_writing: "IELTS Writing",
                    ielts_speaking: "IELTS Speaking", ielts_listening: "IELTS Listening",
                    description: "Description", category: "Category",
                  };
                  const PRIORITY = [
                    "course_name", "degree_level", "duration", "international_fee",
                    "intake_months", "course_location", "ielts_overall", "pte_overall",
                    "cricos_code", "study_mode", "other_requirement",
                    "academic_level", "academic_score",
                    "ielts_reading", "ielts_writing", "ielts_speaking", "ielts_listening",
                    "description", "category",
                  ];
                  const sortedChanges = [...Object.entries(diff.changes)].sort(
                    ([a], [b]) => {
                      const ai = PRIORITY.indexOf(a); const bi = PRIORITY.indexOf(b);
                      return (ai === -1 ? 999 : ai) - (bi === -1 ? 999 : bi);
                    }
                  );
                  const fmtVal = (v: unknown) => {
                    if (v === null || v === undefined || String(v) === "") return null;
                    return String(v);
                  };
                  return (
                    <div className="border rounded-lg overflow-hidden">
                      <div className="bg-amber-50 px-3 py-2 border-b">
                        <p className="text-xs font-semibold text-amber-800">
                          {sortedChanges.length} field{sortedChanges.length !== 1 ? "s" : ""} would change
                        </p>
                      </div>
                      <table className="w-full text-xs">
                        <thead>
                          <tr className="bg-gray-50 border-b">
                            <th className="text-left px-3 py-1.5 font-medium text-gray-500 w-28">Field</th>
                            <th className="text-left px-3 py-1.5 font-medium text-red-600 w-1/2">Current value</th>
                            <th className="text-left px-3 py-1.5 font-medium text-green-700">Replay value</th>
                          </tr>
                        </thead>
                        <tbody>
                          {sortedChanges.map(([field, change]) => (
                            <tr key={field} className="border-b last:border-0">
                              <td className="px-3 py-2 font-medium text-gray-600 whitespace-nowrap align-top">
                                {FIELD_LABELS[field] ?? field}
                              </td>
                              <td className="px-3 py-2 text-red-700 bg-red-50/40 font-mono break-all align-top">
                                {fmtVal(change.old) ?? <span className="text-gray-400 italic not-italic font-sans">empty</span>}
                              </td>
                              <td className="px-3 py-2 text-green-700 bg-green-50/40 font-mono break-all align-top">
                                {fmtVal(change.new) ?? <span className="text-gray-400 italic not-italic font-sans">empty</span>}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  );
                })()}
              </div>
            )}
          </div>

          <DialogFooter className="mt-3 pt-3 border-t flex-wrap gap-2">
            <span className="text-xs text-muted-foreground mr-auto self-center">
              {courseSnaps.length} snapshot{courseSnaps.length !== 1 ? "s" : ""} found
            </span>

            {/* Apply / Keep current — shown only when pre-commit diff exists */}
            {sdReplayResult && !sdReplayResult.commit && sdReplayResult.changed > 0 && !sdReplayError && (
              <>
                <Button
                  size="sm"
                  onClick={() => sourceDialogCourse && void commitInlineReplay(sourceDialogCourse)}
                  disabled={sdReplayCommitting}
                  className="bg-emerald-600 hover:bg-emerald-700 text-white"
                >
                  {sdReplayCommitting
                    ? <><Loader2 className="w-3.5 h-3.5 mr-1 animate-spin" />Applying…</>
                    : <><Check className="w-3.5 h-3.5 mr-1" />Apply replay result</>}
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => { setSdReplayResult(null); setSdReplayError(null); }}
                  disabled={sdReplayCommitting}
                >
                  Keep current
                </Button>
              </>
            )}

            {/* Replay this course — shown when no replay has run yet */}
            {!sdReplayResult && !sdReplayLoading && !sdReplayError && sourceDialogCourse?.courseWebsite && sourceDialogCourse?.scrapeJobId && (
              <Button
                size="sm"
                variant="outline"
                className="text-emerald-700 border-emerald-300 hover:bg-emerald-50"
                onClick={() => sourceDialogCourse && void runInlineReplay(sourceDialogCourse)}
              >
                <RotateCcw className="w-3.5 h-3.5 mr-1" />
                Replay this course
              </Button>
            )}

            <Button
              size="sm"
              variant="outline"
              onClick={closeSourceDialog}
              disabled={sdReplayCommitting}
            >
              {sdReplayResult?.commit ? "Done" : "Close without changes"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

export function ScrapingForTest({ initialReviewState }: { initialReviewState: ScrapingInitialReviewState }) {
  return <ScrapingPage initialReviewState={initialReviewState} />;
}

export default function Scraping() {
  return <ScrapingPage />;
}

function applySavedFeeFields(current: StagedCourse, saved: StagedCourse): StagedCourse {
  const next = { ...current };
  for (const field of SAVED_FEE_FIELDS) {
    if (field in saved) {
      // The response may be a summary without every fee metadata field.
      Object.assign(next, { [field]: saved[field] });
    }
  }
  return next;
}
