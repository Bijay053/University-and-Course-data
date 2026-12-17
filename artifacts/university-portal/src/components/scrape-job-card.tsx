import { useState, useRef, useCallback, useEffect } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/badge";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  Play, StopCircle, Loader2, Globe, CheckCircle2, AlertCircle,
  ChevronsUpDown, Search, Eye, RefreshCw, ChevronDown, X, Zap, TrendingUp,
  Bot, AlertTriangle, CheckCheck, Copy, Check, Radar, RotateCcw,
} from "lucide-react";
import { getFetchErrorMessage, readResponseJson } from "@/lib/readResponseJson";
import { CountrySelect } from "@/components/country-select";
import { useToast } from "@/hooks/use-toast";
import { countPendingReviewCourses } from "@/utils/pending-review-count";
import { CourseReport } from "@/components/course-report";
import { useCan } from "@/components/can";
import { ScrapePromptAssistant } from "@/components/scrape-prompt-assistant";
import { CurrentReviewSummary } from "@/components/current-review-summary";
import { LiveScrapeAssistant } from "@/components/live-scrape-assistant";
import {
  TargetedRetryAllFilteredNotice,
  type TargetedRetryDiagnostic,
} from "@/components/targeted-retry-diagnostic";
import {
  AiRepairProgress,
  type AutonomousRepair,
  type LiveProbe,
} from "@/components/ai-repair-progress";

// ── Types ────────────────────────────────────────────────────────────────────
type UniOption = { id: number; name: string; scrapeUrl?: string | null; feePageUrl?: string | null; requirementsPageUrl?: string | null };
type ScrapeLog = {
  event: string; message?: string; current?: number; total?: number; phase?: string;
  createdAt?: string | null;
  totalFound?: number; imported?: number; skipped?: number; errors?: number;
  kind?: string; drop_pct?: number; dropped_sample?: string[];
  dropped?: number; kept?: number;
  category_count?: number; total_kept?: number; category_pct?: number;
  pattern_breakdown?: Record<string, number>;
  patterns?: string[];
  pipeline_stats?: {
    raw_discovered?: number;
    after_filter?: number;
    filter_drop_pct?: number;
    dropped_sample?: string[];
  } | null;
  /** Granular per-guard skip counts — present only on the "done" event. */
  skip_reasons?: Record<string, number>;
  /** Per-sub-reason sample URLs+names (up to 10 each) — present only on the "done" event. */
  skip_reason_samples?: Record<string, Array<{ url: string; name: string }>>;
  /** Run-level pipeline optimisation savings — present only when ≥1 skip fired. */
  performance_savings?: {
    http_fetches_skipped: number;
    browser_retry_empty_text: number;
    skipped_empty_text: number;
    fallback_skipped_empty_text: number;
    vision_ocr_skipped: number;
    empty_text_ai_skipped: number;
    cpd_skipped: number;
    estimated_seconds_saved: number;
    estimated_ai_calls_saved: number;
    estimated_cost_saved_usd: number;
  } | null;
  html_compaction?: {
    attempts: number;
    accepted: number;
    fail_open: number;
    skipped_small: number;
    input_bytes: number;
    output_bytes: number;
    elapsed_ms: number;
    acceptance_rate: number;
    reduction_rate: number;
    fail_open_reasons: Record<string, number>;
  } | null;
};

export function liveScrapeStageLabel(logs: Array<Pick<ScrapeLog, "phase">>): string {
  for (let i = logs.length - 1; i >= 0; i--) {
    if (logs[i].phase === "prepare") return "Preparing course options…";
    if (logs[i].phase === "resume_check") return "Checking saved course progress…";
    if (logs[i].phase === "stage") return "Saving course records…";
    if (logs[i].phase === "extract") break;
  }
  return "Processing courses…";
}

export type ProviderFailure = {
  provider: string;
  http_status: number;
  kind: string;
  message?: string;
};

export function searchProviderAccessFailure(
  providerFailure: ProviderFailure | null | undefined,
  logs: Array<Pick<ScrapeLog, "message" | "kind">> = [],
): ProviderFailure | null {
  if (
    providerFailure?.provider?.toLowerCase() === "searchstax"
    && (providerFailure.http_status === 401 || providerFailure.http_status === 403)
    && providerFailure.kind === "provider_access_denied"
  ) {
    return providerFailure;
  }

  // Historical jobs predate provider_failure. Keep this deliberately narrow:
  // require the provider name, an HTTP 401/403, and an authentication/access
  // correlation in the same plaintext log line.
  const matched = logs.find(log => {
    const text = `${log.kind ?? ""} ${log.message ?? ""}`;
    return /\bsearchstax\b/i.test(text)
      && /\b(?:http\s*)?(?:401|403)\b/i.test(text)
      && /\b(?:unauthori[sz]ed|forbidden|authentication|access denied|invalid (?:api )?key)\b/i.test(text);
  });
  return matched ? {
    provider: "searchstax",
    http_status: /\b(?:http\s*)?403\b/i.test(`${matched.kind ?? ""} ${matched.message ?? ""}`) ? 403 : 401,
    kind: "provider_access_denied",
  } : null;
}

function providerSafeLogMessage(log: Pick<ScrapeLog, "event" | "message">, failure: ProviderFailure | null): string {
  if (failure?.provider.toLowerCase() === "searchstax" && /\bsearchstax\b/i.test(log.message ?? "")) {
    return "Course search unavailable (provider access denied).";
  }
  return log.message || log.event;
}

export function runtimeProgressFromStatus(data: {
  current?: number;
  total?: number;
  totalFound?: number;
}): { current: number; total: number } | null {
  const total = data.totalFound ?? data.total ?? 0;
  if (total <= 0) return null;
  return {
    current: Math.min(Math.max(data.current ?? 0, 0), total),
    total,
  };
}

export function isCategoryPageWarningStale(
  warningTotal: number | undefined,
  runtimeTotal: number,
): boolean {
  return warningTotal !== undefined && warningTotal !== runtimeTotal;
}

const EXPECTED_POLICY_SKIP_REASONS = new Set([
  "online_only",
  "domestic_only",
  "part_time_only",
  "non_degree_program",
  // These are deterministic safety outcomes, not transient discovery
  // failures. Re-running with fresh discovery applies the same rules and
  // cannot recover them.
  "not_listed_in_international_fee_schedule",
  "sit_course_panel_missing",
  "duplicate_url_in_job",
]);

export function countSuspiciousSkipped(
  totalSkipped: number,
  skipReasons?: Record<string, number>,
): number {
  if (!skipReasons) return totalSkipped;
  const expectedPolicySkips = Object.entries(skipReasons).reduce(
    (total, [reason, count]) => {
      const normalizedReason = reason
        .trim()
        .toLowerCase()
        .replace(/^rejected(?::|_)+/, "")
        .replace(/^_+/, "");
      return total + (
        EXPECTED_POLICY_SKIP_REASONS.has(normalizedReason) ? Math.max(0, count) : 0
      );
    },
    0,
  );
  return Math.max(0, totalSkipped - expectedPolicySkips);
}

export function hasReviewableCourses(
  summary: { imported: number } | null,
  pendingReviewCount: number | null,
): boolean {
  return pendingReviewCount !== 0 && (
    (pendingReviewCount ?? 0) > 0 || (summary?.imported ?? 0) > 0
  );
}

export function isConfigurationWaitingResponse(status: number, message: string): boolean {
  return status === 409
    && /\bconfigur(?:ation|ing|ed)\b/i.test(message)
    && /\bno scrape\b/i.test(message);
}

export function hasCompletedExtractionErrors(
  phase: string,
  summary: { errors: number } | null,
): boolean {
  return phase === "done" && (summary?.errors ?? 0) > 0;
}
export function shouldOfferIdenticalContinuation({
  completedJobId,
  errors,
  unresolvedCount,
  isContinuation,
  browserRescueAttempted,
  browserRescueWasBlocked,
}: {
  completedJobId: string | null;
  errors: number;
  unresolvedCount: number | null;
  isContinuation: boolean;
  browserRescueAttempted: boolean;
  browserRescueWasBlocked: boolean;
}): boolean {
  return Boolean(
    completedJobId
    && errors > 0
    && (unresolvedCount ?? 0) > 0
    && !isContinuation
    && !browserRescueAttempted
    && !browserRescueWasBlocked
  );
}

export function onlyKnownExcludedUrls(urls?: string[]): boolean {
  return Boolean(urls?.length) && urls!.every(value => {
    try {
      const url = new URL(value);
      return ["law.ac.uk", "www.law.ac.uk"].includes(url.hostname)
        && /^\/study\/(?:undergraduate|postgraduate)\/[^/]+\/[^/]+\/online\/?$/i.test(url.pathname);
    } catch {
      return false;
    }
  });
}

export function shouldShowAutomaticUrlRepair(
  repairJobId: string | null,
  warningKind: "high_drop_rate" | "category_pages" | null,
): boolean {
  return Boolean(repairJobId && warningKind === "high_drop_rate");
}

export function repairJobIdForTerminalState(
  completedJobId: string | null,
  activeJobId: string | null,
  phase: string,
): string | null {
  return completedJobId ?? (phase === "error" ? activeJobId : null);
}

export function shouldShowScrapeDiagnostics(
  completedJobId: string | null,
  phase: string,
): boolean {
  return Boolean(
    completedJobId
    && (phase === "done" || phase === "error")
  );
}

export function isAruOfficialScrapeUrl(url: string | null | undefined): boolean {
  if (!url) return false;
  try {
    return new URL(url).hostname.toLowerCase() === "www.aru.ac.uk";
  } catch {
    return false;
  }
}

type QualityAction = {
  action_type: string;
  target_fields: string[];
  reason: string;
  executed: boolean;
  skipped_reason: string;
  result: string;
  courses_improved: number;
};
type QualityData = {
  job_id: string;
  current_avg_completeness: number;
  last_run: {
    timestamp: string;
    job_id: string;
    overall_before: number;
    overall_after: number;
    inline_improved: number;
    celery_dispatched: string[];
    actions: QualityAction[];
  } | null;
  performance: {
    jobs_in_gap: number;
    jobs_above_threshold: number;
    pushed_above_threshold: boolean;
    completeness_gain_pct: number;
  };
};

const ACTION_LABELS: Record<string, string> = {
  pdf_extraction: "PDF Backfill",
  repair_extractor: "Repair Extractor",
  browser_retry: "Browser Retry",
  manual_review: "Manual Review",
  api_promotion: "API Promotion",
};

// ── AI Repair Agent types ─────────────────────────────────────────────────────
type AIRepairPatch = { section: string | null; field: string | null; new_value: unknown };
type QualityMetrics = {
  total_staged:       number;
  drop_rate:          number;
  fee_pct:            number;
  ielts_pct:          number;
  intakes_pct:        number;
  location_pct:       number;
  degree_level_pct:   number;
  mode_pct:           number;
  duration_pct:       number;
};
type QualitySnapshot = {
  total_staged:     number;
  fee_pct:          number;
  ielts_pct:        number;
  intakes_pct:      number;
  location_pct:     number;
  degree_level_pct: number;
  mode_pct:         number;
  duration_pct:     number;
};
type PredictedFills = {
  discovery_rescued?:        number;
  ielts_fills?:              number;
  location_junk_removed?:    number;
  location_strip_count?:     number;
  english_central_page_set?: boolean;
  fees_central_page_set?:    boolean;
  online_only_disabled?:     boolean;
  domestic_only_disabled?:   boolean;
};
type SuccessCriteria = {
  discovery_ok:    boolean;
  fee_ok:          boolean;
  ielts_ok:        boolean;
  location_ok:     boolean;
  mode_ok:         boolean;
  degree_level_ok: boolean;
  criteria_pass:   number;
  overall_ok:      boolean;
};
type AIRepairAttempt = {
  attempt_number:        number;
  phase:                 string;
  diagnosis:             string;
  root_cause:            string;
  confidence:            number;
  explanation:           string;
  patches_proposed?:     AIRepairPatch[];
  patches_applied?:      AIRepairPatch[] | null;
  validation_errors?:    string[] | null;
  before_pass_count:     number;
  after_pass_count:      number;
  total_test_urls:       number;
  rescued_sample?:       string[] | null;
  ai_cost_usd:           number;
  patch_applied_ok:      boolean;
  patch_error?:          string | null;
  recipe_patch_applied?: string[] | null;
  quality_before?:       QualityMetrics;
  quality_predicted?:    QualityMetrics;
  quality_after?:        QualityMetrics;
  quality_delta?:        Partial<Record<keyof QualityMetrics, number>>;
  predicted_fills?:      PredictedFills;
  success_criteria?:     SuccessCriteria;
  courses_rescanned?:    number;
  rollback_status?:      "not_needed" | "unchanged" | "restored" | "failed";
  outcome?:              "accepted" | "rejected" | "no_change" | "rolled_back" | "failed";
  extraction_validation?: {
    accepted: boolean;
    rollback_status: string;
    reports: Array<{
      field: string;
      accepted: boolean;
      samples_tested: number;
      missing_filled: number;
      regressions: number;
      rejection_reasons: string[];
      samples: Array<{ url?: string; before: unknown; after: unknown; method: string; preserved: boolean }>;
    }>;
  } | null;
};
export function repairStatusHasValidRuns(data: unknown): boolean {
  if (!data || typeof data !== "object") return false;
  const payload = data as Partial<AIRepairSession>;
  const runs = payload.runs ?? [payload];
  return Array.isArray(runs) && runs.length > 0 && runs.every(run =>
    run && typeof run.session_id === "string" && run.session_id.trim().length > 0
    && typeof run.job_id === "string" && run.job_id.trim().length > 0
    && Array.isArray(run.attempts)
    && ["queued","starting","running","completed","failed","not_started"].includes(run.status ?? "")
  );
}

type AIRepairSession = {
  session_id:      string;
  job_id:          string;
  status:          "queued" | "starting" | "running" | "completed" | "failed" | "not_started";
  current_attempt: number;
  attempts:        AIRepairAttempt[];
  final_verdict:   string | null;
  uni_name:        string | null;
  started_at:      string | null;
  completed_at:    string | null;
  error:           string | null;
  max_attempts?:   number;
  live_probe?:     LiveProbe;
  audience_evidence?: import("./audience-evidence-panel").AudienceEvidence[];
  audience_proposals?: import("./audience-evidence-panel").AudienceProposal[];
  audience_reviews?: Array<{
    url?: string;
    title?: string;
    evidence: import("./audience-evidence-panel").AudienceEvidence;
    proposal: import("./audience-evidence-panel").AudienceProposal;
  }>;
  autonomous?:     AutonomousRepair;
  rollback_status?: "unchanged" | "restored" | "failed";
  source?: "durable_audit";
  snapshot_refs?: Array<{
    snapshot_id: number | null;
    url: string;
    type: string;
    availability?: "available" | "expired" | "missing" | "unavailable";
    available?: boolean;
    expires_at?: string | null;
  }>;
  snapshot_reference_counts?: {
    available: number;
    expired: number;
    missing: number;
    unavailable: number;
  };
  runs?: AIRepairSession[];
};

type ActiveRepairReference = {
  jobId: string;
  sessionId: string;
  status: string;
};

export function activeRepairFromStartConflict(payload: unknown): ActiveRepairReference | null {
  if (!payload || typeof payload !== "object") return null;
  const active = (payload as { active_repair?: unknown }).active_repair;
  if (!active || typeof active !== "object") return null;
  const record = active as Record<string, unknown>;
  if (typeof record.job_id !== "string" || !record.job_id.trim()) return null;
  if (typeof record.session_id !== "string" || !record.session_id.trim()) return null;
  return {
    jobId: record.job_id,
    sessionId: record.session_id,
    status: typeof record.status === "string" ? record.status : "running",
  };
}

// ── AI Diagnostic types ───────────────────────────────────────────────────────
type DiagnoseRootCause = { issue: string; explanation: string; severity: "high" | "medium" | "low" };
type DiagnoseAction    = { action: string; detail: string; auto_fixable: boolean; fix_type?: "config" | "recipe_fix" | "platform_bug" };
type DiagnosisPayload  = {
  summary: string;
  root_causes: DiagnoseRootCause[];
  recommended_actions: DiagnoseAction[];
  discovery_verdict?: string;
  location_verdict?: string;
};
type LevelBreakdown = {
  undergraduate: number;
  postgraduate: number;
  research: number;
  other: number;
  unknown: number;
};
type FilterConfigSnapshot = {
  allow_url_patterns?: string[];
  must_contain?: string[];
  block_url_patterns?: string[];
  course_detail_url_patterns?: string[];
};
type DeterministicIssue = {
  issue: string;
  severity: "critical" | "warning";
  check: string;
  detail: string;
  potential_causes?: string[];
  recipe_patch?: Record<string, unknown>;
  recipe_patch_description?: string;
  filter_config_changed_since_run?: boolean;
};
type DiagnoseResult = {
  ok: boolean;
  job_id: string;
  university?: string;
  university_id?: number;
  job_stats?: { total_found: number; imported: number; skipped: number; errors: number; avg_completeness_pct: number };
  bad_location_samples?: string[];
  level_breakdown?: LevelBreakdown;
  deterministic_issues?: DeterministicIssue[];
  diagnosis?: DiagnosisPayload;
  fallback?: DiagnosisPayload;
  suggested_config?: Record<string, unknown>;
  filter_config_snapshot?: FilterConfigSnapshot | null;
  filter_config_fingerprint?: string | null;
  filter_repair_blocked?: boolean;
  filter_repair_block_reason?: string | null;
  error?: string;
};

export type ScrapeJobCardProps = {
  /** Stable persistence identity. Never changes when neighboring cards are removed. */
  slotId: number;
  /** Current visual position, used only for the user-facing slot number. */
  slotIndex: number;
  universities: UniOption[];
  /** Optional university to preselect when opening a new card. */
  defaultUniversityId?: number;
  /** Persisted visible review rows override the completion-time snapshot. */
  currentReview?: { jobId: string; count: number; runCount?: number };
  onReviewReady: (jobId: string, uniName: string, force?: boolean) => void;
  onReportStarted?: () => void;
  onRemove?: () => void;
  canRemove?: boolean;
  /** Incremented by the parent's "Cancel All" action to force-reset this card. */
  forceResetKey?: number;
  /** Running server job attached when opening /scraping in another browser/tab. */
  initialJobId?: string;
  initialStartedAt?: string | null;
  initialStatus?: string | null;
};

const MAX_LOGS = 5000;
const POLL_BASE = 1500;
const POLL_MAX = 10000;
const ALL = "__new__";

// ── Small helpers ─────────────────────────────────────────────────────────────

/** Extract a short human-readable reason from a raw Python exception string. */
function shortRepairError(err: string | null | undefined): string {
  if (!err) return "";
  // asyncpg / SQLAlchemy column errors  →  e.g. column "course_url" does not exist
  const colMatch = err.match(/column "([^"]+)" does not exist/i);
  if (colMatch) return `DB column "${colMatch[1]}" not found`;
  // relation / table not found
  const relMatch = err.match(/relation "([^"]+)" does not exist/i);
  if (relMatch) return `DB table "${relMatch[1]}" not found`;
  // permission denied
  if (/permission denied/i.test(err)) return "DB permission denied";
  // connection refused / timeout
  if (/connection refused|could not connect/i.test(err)) return "DB connection refused";
  if (/timeout/i.test(err)) return "DB timeout";
  // asyncpg inner message after ">:"
  const asyncpgMatch = err.match(/>:\s*(.+?)(?:\n|HINT|$)/);
  if (asyncpgMatch) return asyncpgMatch[1].trim().slice(0, 120);
  // strip leading exception type wrapper and return first meaningful line
  const firstLine = err.replace(/^\([\w.]+\)\s*/m, "").split(/\n/)[0].trim();
  return firstLine.slice(0, 120);
}

function fmt(ms: number) {
  const s = Math.max(0, Math.round(ms / 1000));
  const m = Math.floor(s / 60);
  return m > 0 ? `${m}m ${s % 60}s` : `${s}s`;
}

export function parseServerTimestampMs(value: string | null | undefined): number | null {
  if (!value || typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  // Normalize naive ISO timestamps (missing timezone designator) as UTC.
  const hasTz = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(trimmed);
  const parsed = Date.parse(hasTz ? trimmed : `${trimmed}Z`);
  return Number.isFinite(parsed) ? parsed : null;
}

function logColor(event: string, phase?: string) {
  if (event === "error") return "text-red-400";
  if (event === "done") return "text-green-400 font-semibold";
  if (event === "warn") return "text-amber-400";
  if (event === "progress") return "text-blue-400";
  if (phase === "extract") return "text-emerald-300";
  if (phase === "discover" || phase === "fetch") return "text-cyan-400";
  if (phase === "classify") return "text-violet-400";
  if (phase === "stage") return "text-yellow-400";
  return "text-gray-400";
}

// ── Mini university combobox ──────────────────────────────────────────────────
function UniPicker({ value, onChange, universities, disabled }: {
  value: string; onChange: (v: string) => void; universities: UniOption[]; disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const filtered = universities.filter((u) => u.name.toLowerCase().includes(search.toLowerCase())).slice(0, 40);
  const label = value === ALL ? "+ Create new" : (universities.find((u) => String(u.id) === value)?.name ?? "Select university…");

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          disabled={disabled}
          className="flex w-full items-center justify-between rounded-md border border-input bg-white px-3 py-2 text-sm h-9 disabled:opacity-50 disabled:cursor-not-allowed hover:bg-gray-50 truncate"
        >
          <span className="truncate">{label}</span>
          <ChevronsUpDown className="ml-2 h-3.5 w-3.5 shrink-0 opacity-50" />
        </button>
      </PopoverTrigger>
      <PopoverContent className="w-72 p-2 z-50" align="start">
        <div className="flex items-center gap-1.5 border rounded px-2 py-1 mb-1.5 bg-white">
          <Search className="w-3.5 h-3.5 text-muted-foreground shrink-0" />
          <input
            autoFocus
            placeholder="Search…"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="flex-1 text-sm outline-none bg-transparent"
          />
        </div>
        <div className="max-h-52 overflow-y-auto space-y-0.5">
          <button type="button" onClick={() => { onChange(ALL); setOpen(false); }}
            className="flex w-full items-center rounded px-2 py-1.5 text-sm hover:bg-accent hover:text-accent-foreground">
            <span className="text-blue-600 font-medium">+ Create New University</span>
          </button>
          {filtered.map((u) => (
            <button key={u.id} type="button" onClick={() => { onChange(String(u.id)); setOpen(false); setSearch(""); }}
              className="flex w-full items-center rounded px-2 py-1.5 text-sm hover:bg-accent hover:text-accent-foreground">
              <span className="truncate">{u.name}</span>
              {u.scrapeUrl && <span className="ml-2 text-green-600 text-xs shrink-0">(saved)</span>}
            </button>
          ))}
          {filtered.length === 0 && <div className="py-4 text-center text-xs text-muted-foreground">No match</div>}
        </div>
      </PopoverContent>
    </Popover>
  );
}

// ── Main component ────────────────────────────────────────────────────────────
export function ScrapeJobCard({ slotId, slotIndex, universities, defaultUniversityId, currentReview, onReviewReady, onReportStarted, onRemove, canRemove, forceResetKey, initialJobId, initialStartedAt, initialStatus }: ScrapeJobCardProps) {
  const { toast } = useToast();
  const { can } = useCan();
  const slotKey = `scrape_slot_${slotId}_jobId`;
  const startTimeKey = `scrape_slot_${slotId}_startTime`;
  const defaultUniversity = defaultUniversityId == null
    ? undefined
    : universities.find((university) => university.id === defaultUniversityId);
  const [selectedUni, setSelectedUni] = useState(
    defaultUniversity ? String(defaultUniversity.id) : "",
  );
  const [scrapeUrl, setScrapeUrl] = useState(defaultUniversity?.scrapeUrl ?? "");
  const [newUniName, setNewUniName] = useState("");
  const [newUniCountry, setNewUniCountry] = useState("");
  const [newUniCity, setNewUniCity] = useState("");
  const [feePageUrl, setFeePageUrl] = useState("");
  const [requirementsPageUrl, setRequirementsPageUrl] = useState("");
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [fastMode, setFastMode] = useState(false);
  const [fullCatalogueReviewOnly, setFullCatalogueReviewOnly] = useState(false);

  const [phase, setPhase] = useState<"idle" | "running" | "waiting" | "done" | "error">("idle");
  const [jobStatus, setJobStatus] = useState<"queued" | "running" | "awaiting_approval" | null>(null);
  const [scraping, setScraping] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [logs, setLogs] = useState<ScrapeLog[]>([]);
  const [copiedLogs, setCopiedLogs] = useState(false);
  const [activeJobId, setActiveJobId] = useState<string | null>(null);
  const [uniName, setUniName] = useState("");
  const [progress, setProgress] = useState<{ current: number; total: number } | null>(null);
  const [startTime, setStartTime] = useState<number | null>(null);
  // Tracks when course *extraction* actually began (after discovery completes).
  // Using startTime for ETA inflates it hugely — discovery can take 5-9 minutes
  // and those minutes get divided into the per-course rate, making 5s/course
  // look like 86s/course and producing wildly wrong ETAs like "134m left".
  const extractionStartRef = useRef<number | null>(null);
  const [now, setNow] = useState(Date.now());
  const [resultSummary, setResultSummary] = useState<{ imported: number; skipped: number; errors: number } | null>(null);
  const [failedUrls, setFailedUrls] = useState<Array<{ url: string; reason: string; detail?: string; courseName?: string }>>([]);
  const [autoRetryDiagnosis, setAutoRetryDiagnosis] = useState<{ summary: string; remainingCount: number } | null>(null);
  type UniversitySummary = {
    catalogueTotal: number;
    found: number;
    eligible: number;
    pending: number;
    held: number;
    excluded: number;
    approved: number;
    tbcCount: number;
    excludedByReason: Record<string, number>;
    fullDiscoveryPassed: boolean;
  };
  const [universitySummary, setUniversitySummary] = useState<UniversitySummary | null>(null);
  const [completedSkipReasons, setCompletedSkipReasons] = useState<Record<string, number> | undefined>();
  const [completedJobId, setCompletedJobId] = useState<string | null>(null);
  const [targetedRetryDiagnostic, setTargetedRetryDiagnostic] = useState<TargetedRetryDiagnostic | null>(null);
  // `imported` is the total staged by the scrape. The Review screen only shows
  // rows still awaiting a decision, so keep its count independently.
  const [pendingReviewCount, setPendingReviewCount] = useState<number | null>(null);
  const [pendingRunCount, setPendingRunCount] = useState<number | null>(null);
  const pendingReviewCountJobRef = useRef<string | null>(null);
  const visiblePendingReviewCount = currentReview?.jobId === completedJobId
    ? currentReview.count : pendingReviewCount;
  const visiblePendingRunCount = currentReview?.jobId === completedJobId && typeof currentReview.runCount === "number"
    ? currentReview.runCount : pendingRunCount;
  const [continuingUnresolved, setContinuingUnresolved] = useState(false);
  const [browserRescueAttempted, setBrowserRescueAttempted] = useState(false);
  const [isContinuationJob, setIsContinuationJob] = useState(false);
  const [unresolvedCount, setUnresolvedCount] = useState<number | null>(null);
  const [continuableUnresolvedCount, setContinuableUnresolvedCount] = useState<number | null>(null);
  const [exhaustedUnresolvedCount, setExhaustedUnresolvedCount] = useState<number | null>(null);
  const [recoveringSkipped, setRecoveringSkipped] = useState(false);
  const [providerFailure, setProviderFailure] = useState<ProviderFailure | null>(null);

  // Snapshot badge state — loaded after job completes
  type SnapshotSummary = {
    snapshot_count: number;
    has_snapshots: boolean;
    replay_available: boolean;
    latest_snapshot_at: string | null;
    s3_enabled: boolean;
  };
  const [snapshotSummary, setSnapshotSummary] = useState<SnapshotSummary | null>(null);
  const [snapshotSummaryLoading, setSnapshotSummaryLoading] = useState(false);

  // Latest replay-ready job for the selected university (used by "Replay from Snapshot" button)
  const [latestReplayJobId, setLatestReplayJobId] = useState<string | null>(null);

  // ── Inline replay state ───────────────────────────────────────────────────
  type ReplayLog = { event: string; message: string; current?: number; total?: number };
  type ReplayResult = { staged?: number; imported?: number; errors?: number; job_id?: string };
  const [replayPhase, setReplayPhase] = useState<"idle" | "running" | "done" | "error">("idle");
  const [replayLogs, setReplayLogs] = useState<ReplayLog[]>([]);
  const [replayElapsed, setReplayElapsed] = useState(0);
  const [replayResult, setReplayResult] = useState<ReplayResult | null>(null);
  const [replayError, setReplayError] = useState<string | null>(null);
  const replayAbortRef = useRef<AbortController | null>(null);
  const replayLogContainerRef = useRef<HTMLDivElement>(null);

  const [qualityData, setQualityData] = useState<QualityData | null>(null);
  const [qualityLoading, setQualityLoading] = useState(false);
  const [qualityError, setQualityError] = useState<string | null>(null);
  // Optimizer run lifecycle: idle → queued → polling → done
  const [qualityStatus, setQualityStatus] = useState<"idle" | "queued" | "polling" | "done">("idle");
  const [showQualityPanel, setShowQualityPanel] = useState(true);
  const qualityPollRef = useRef<number | null>(null);
  const qualityTriggerTimeRef = useRef<number>(0);

  // Fetch snapshot summary once when a job completes
  useEffect(() => {
    if (!completedJobId) { setSnapshotSummary(null); return; }
    let cancelled = false;
    setSnapshotSummaryLoading(true);
    fetch(`/api/scrape/snapshots/${completedJobId}/summary`, { credentials: "include" })
      .then((r) => r.ok ? r.json() : null)
      .then((data) => { if (!cancelled && data) setSnapshotSummary(data as SnapshotSummary); })
      .catch(() => {})
      .finally(() => { if (!cancelled) setSnapshotSummaryLoading(false); });
    return () => { cancelled = true; };
  }, [completedJobId]);

  // Pipeline optimisation savings from the done event
  const [performanceSavings, setPerformanceSavings] = useState<{
    http_fetches_skipped: number;
    vision_ocr_skipped: number;
    empty_text_ai_skipped: number;
    browser_retry_empty_text: number;
    skipped_empty_text: number;
    fallback_skipped_empty_text: number;
    cpd_skipped: number;
    estimated_seconds_saved: number;
    estimated_ai_calls_saved: number;
    estimated_cost_saved_usd: number;
  } | null>(null);

  // Category landing page rejection breakdown from the done event
  const [categoryDiagnostics, setCategoryDiagnostics] = useState<{
    skipReasons: Record<string, number>;
    skipReasonSamples: Record<string, Array<{ url: string; name: string }>>;
  } | null>(null);

  // AI Diagnostic state
  const [diagnoseResult, setDiagnoseResult] = useState<DiagnoseResult | null>(null);
  const [diagnoseLoading, setDiagnoseLoading] = useState(false);
  const [showDiagnosePanel, setShowDiagnosePanel] = useState(false);
  const [applyingFix, setApplyingFix] = useState(false);
  const [fixApplied, setFixApplied] = useState(false);

  type UrlFilterWarning = {
    kind: "high_drop_rate" | "category_pages";
    ruleType?: "block" | "allow" | "must_contain" | "course_detail" | "unknown";
    patternBreakdown?: Record<string, number>;
    dropPct?: number; dropped?: number; kept?: number;
    droppedSample?: string[];
    categoryPct?: number; categoryCount?: number; totalKept?: number;
  };
  const [urlFilterWarning, setUrlFilterWarning] = useState<UrlFilterWarning | null>(null);

  // URL filter test tool state
  type UrlTestResult = { url: string; passed: boolean; drop_reason?: string | null; matching_allow_pattern?: string | null; blocking_block_pattern?: string | null; matching_course_detail_pattern?: string | null };
  type UrlTestSummary = { total: number; kept_count: number; dropped_count: number; drop_pct: number };
  const [urlTestInput, setUrlTestInput] = useState("");
  const [urlTestResults, setUrlTestResults] = useState<{ results: UrlTestResult[]; summary: UrlTestSummary } | null>(null);
  const [urlTestLoading, setUrlTestLoading] = useState(false);
  const [urlTestError, setUrlTestError] = useState<string | null>(null);
  const [showUrlTestPanel, setShowUrlTestPanel] = useState(false);

  // Auto API Discovery state
  type ApiDiscCandidate = {
    url: string;
    method: string;
    score: number;
    confidence: "high" | "medium" | "low";
    content_type: string;
    size_bytes: number;
    fields_found: string[];
    page_count: number;
    sample_keys: string[];
    suggested_yaml: string;
    is_paginated: boolean;
    pagination_param: string;
  };
  type ApiDiscResult = {
    status: "running" | "done" | "error";
    candidates: ApiDiscCandidate[];
    sample_urls: string[];
    uni_hostname: string;
    uni_id: number;
    error?: string;
  };
  const [apiDiscJobId, setApiDiscJobId] = useState<string | null>(null);
  const [apiDiscStatus, setApiDiscStatus] = useState<"idle" | "running" | "done" | "error">("idle");
  const [apiDiscResult, setApiDiscResult] = useState<ApiDiscResult | null>(null);
  const [apiDiscError, setApiDiscError] = useState<string | null>(null);
  const [apiDiscCopied, setApiDiscCopied] = useState<number | null>(null);
  const apiDiscPollRef = useRef<number | null>(null);

  type ApplyState = {
    status: "idle" | "smoke-running" | "smoke-done" | "smoke-error" | "applying" | "applied" | "error";
    error?: string;
    slug?: string;
    smokeResult?: {
      ok: boolean;
      courses_found: number;
      sample_titles: string[];
      fields_detected: string[];
      error?: string | null;
    };
  };
  const [applyStates, setApplyStates] = useState<Record<number, ApplyState>>({});

  // Smart YAML Fix repair candidates state
  type RepairCandidateData = {
    id: string;
    label: string;
    description: string;
    proposed_yaml: string | null;
    recipe_patch: Record<string, unknown>;
    confidence: number;
    expected_gain: number;
    problem_addressed?: string;
    simulation?: { before_count: number; after_count: number; method: string; note?: string };
    expected_filter_config?: FilterConfigSnapshot;
    expected_filter_config_fingerprint?: string;
  };
  const [repairCandidates, setRepairCandidates] = useState<RepairCandidateData[] | null>(null);
  const [repairLoading, setRepairLoading] = useState(false);
  const [validateResult, setValidateResult] = useState<{ before: number; after: number; total: number; sample_rescued?: string[] } | null>(null);
  const [validateLoading, setValidateLoading] = useState(false);
  const [applyingRepairFix, setApplyingRepairFix] = useState(false);
  const [repairFixApplied, setRepairFixApplied] = useState(false);

  // AI Repair Agent state
  const [aiRepairSession, setAiRepairSession] = useState<AIRepairSession | null>(null);
  const [aiRepairRuns, setAiRepairRuns] = useState<AIRepairSession[]>([]);
  const [selectedAiRepairRunId, setSelectedAiRepairRunId] = useState<string | null>(null);
  const [aiRepairLoading, setAiRepairLoading] = useState(false);
  const [aiRepairPolling, setAiRepairPolling] = useState(false);
  const [courseReportOpenRequest, setCourseReportOpenRequest] = useState(0);
  const openOfficialCourseReport = () => {
    setCourseReportOpenRequest(value => value + 1);
    requestAnimationFrame(() => {
      document.getElementById(`course-report-${slotIndex}`)
        ?.scrollIntoView?.({ behavior: "smooth", block: "start" });
    });
  };
  const [aiRepairJobId, setAiRepairJobId] = useState<string | null>(null);
  const [showAiRepairLog, setShowAiRepairLog] = useState(false);
  const [aiRepairViewKind, setAiRepairViewKind] = useState<"saved" | "live" | null>(null);
  const aiRepairRequestRef = useRef(0);
  const liveAiRepairSessionIdRef = useRef<string | null>(null);
  const repairJobIdentityRef = useRef<string | null>(null);
  const aiRepairAutoRetryArmedRef = useRef(false);
  const repairJobId = repairJobIdForTerminalState(
    completedJobId,
    activeJobId,
    phase,
  );

  const pollRef = useRef<number | null>(null);
  const logIndexRef = useRef(0);
  const pollInFlightRef = useRef(false);
  const pollFailRef = useRef(0);
  const logEndRef = useRef<HTMLDivElement>(null);
  const logContainerRef = useRef<HTMLDivElement>(null);
  const doneLogRef = useRef<HTMLDivElement>(null);
  const submittingRef = useRef(false);

  useEffect(() => {
    const selected = aiRepairRuns.find(run => run.session_id === selectedAiRepairRunId);
    if (selected) setAiRepairSession(selected);
  }, [aiRepairRuns, selectedAiRepairRunId]);

  // Restore any in-progress or undismissed finished job after navigation or from server /api/scrape/slots
  useEffect(() => {
    const savedJobId = sessionStorage.getItem(slotKey) || initialJobId;
    if (!savedJobId) return;
    if (activeJobId === savedJobId && (phase === "running" || phase === "done")) return;
    sessionStorage.setItem(slotKey, savedJobId);
    const terminalStatuses = new Set([
      "completed", "completed_with_warnings", "failed", "failed_degraded", "stopped", "cancelled",
    ]);
    const isFinished = Boolean(initialStatus && terminalStatuses.has(initialStatus));
    setActiveJobId(savedJobId);
    if (isFinished) {
      // Finished runs must load with their final status immediately — never flash "Running" or Stop.
      setScraping(false);
      setPhase("done");
      pollJobStatus(savedJobId);
      return;
    }
    setScraping(true);
    setPhase("running");
    // Restore elapsed timer — prefer server startedAt when provided, else saved start time
    const serverT0 = parseServerTimestampMs(initialStartedAt);
    const savedT0 = sessionStorage.getItem(startTimeKey);
    const t0 = serverT0 ?? (savedT0 ? parseInt(savedT0, 10) : null);
    if (t0 !== null && Number.isFinite(t0)) {
      setStartTime(t0);
      sessionStorage.setItem(startTimeKey, String(t0));
    }
    setNow(Date.now());
    pollJobStatus(savedJobId);
  }, [initialJobId, initialStartedAt, initialStatus]); // eslint-disable-line react-hooks/exhaustive-deps

  // Tick the clock every second while running
  useEffect(() => {
    if (!scraping && phase !== "running") return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [scraping, phase]);

  // Track whether the user has scrolled up from the bottom of the live log.
  // When true, new log lines do NOT force a scroll-to-bottom so the user can
  // read earlier lines in peace. Auto-scroll resumes as soon as they scroll
  // back to within 40 px of the bottom.
  const userScrolledUpRef = useRef(false);
  // Set to true just before a programmatic scroll so the resulting onScroll
  // event doesn't mistakenly reset userScrolledUpRef to false.
  const skipNextScrollEventRef = useRef(false);

  // Scroll logs to bottom — skipped when the user has manually scrolled up.
  useEffect(() => {
    const el = logContainerRef.current;
    if (!el || userScrolledUpRef.current) return;
    skipNextScrollEventRef.current = true;
    el.scrollTop = el.scrollHeight;
  }, [logs]);

  // When transitioning to done, scroll the done-state log panel to the bottom
  // so the user sees the most recent extraction lines, not the old discovery logs.
  useEffect(() => {
    if (phase === "done" && doneLogRef.current) {
      doneLogRef.current.scrollTop = doneLogRef.current.scrollHeight;
    }
  }, [phase, logs]);

  // Autoscroll replay log panel
  useEffect(() => {
    const el = replayLogContainerRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
  }, [replayLogs]);

  // Tick elapsed timer while replay is running
  useEffect(() => {
    if (replayPhase !== "running") { setReplayElapsed(0); return; }
    setReplayElapsed(0);
    const t = setInterval(() => setReplayElapsed(s => s + 1), 1000);
    return () => clearInterval(t);
  }, [replayPhase]);

  const resetToIdle = useCallback(() => {
    ++aiRepairRequestRef.current;
    if (pollRef.current) clearTimeout(pollRef.current);
    pollRef.current = null;
    pollInFlightRef.current = false;
    pollFailRef.current = 0;
    logIndexRef.current = 0;
    sessionStorage.removeItem(slotKey);
    sessionStorage.removeItem(startTimeKey);
    setScraping(false);
    setStopping(false);
    setProgress(null);
    setStartTime(null);
    extractionStartRef.current = null;
    setActiveJobId(null);
    setPhase("idle");
    setJobStatus(null);
    setLogs([]);
    setResultSummary(null);
    setFailedUrls([]);
    setAutoRetryDiagnosis(null);
    setCompletedSkipReasons(undefined);
    pendingReviewCountJobRef.current = null;
    setPendingReviewCount(null);
    setPerformanceSavings(null);
    setCompletedJobId(null);
    setTargetedRetryDiagnostic(null);
    setProviderFailure(null);
    setBrowserRescueAttempted(false);
    setFullCatalogueReviewOnly(false);
    setIsContinuationJob(false);
    setUnresolvedCount(null);
    setContinuableUnresolvedCount(null);
    setExhaustedUnresolvedCount(null);
    setSnapshotSummary(null);
    setSnapshotSummaryLoading(false);
    setQualityData(null);
    setQualityError(null);
    setQualityStatus("idle");
    if (qualityPollRef.current) { clearTimeout(qualityPollRef.current); qualityPollRef.current = null; }
    setUniName("");
    setUrlFilterWarning(null);
    setUrlTestInput("");
    setUrlTestResults(null);
    setUrlTestError(null);
    setShowUrlTestPanel(false);
    setRepairCandidates(null);
    setRepairLoading(false);
    setValidateResult(null);
    setValidateLoading(false);
    setApplyingRepairFix(false);
    setRepairFixApplied(false);
    setAiRepairPolling(false);
    setAiRepairSession(null);
    setAiRepairRuns([]);
    setSelectedAiRepairRunId(null);
    setShowAiRepairLog(false);
    setAiRepairViewKind(null);
    liveAiRepairSessionIdRef.current = null;
    repairJobIdentityRef.current = null;
    setCategoryDiagnostics(null);
    setApiDiscJobId(null);
    setApiDiscStatus("idle");
    setApiDiscResult(null);
    setApiDiscError(null);
    setApiDiscCopied(null);
    setApplyStates({});
    if (apiDiscPollRef.current) { clearTimeout(apiDiscPollRef.current); apiDiscPollRef.current = null; }
  }, [slotKey, startTimeKey]);

  // ── Inline replay handlers ────────────────────────────────────────────────
  const resetReplay = useCallback(() => {
    if (replayAbortRef.current) { replayAbortRef.current.abort(); replayAbortRef.current = null; }
    setReplayPhase("idle");
    setReplayLogs([]);
    setReplayResult(null);
    setReplayError(null);
  }, []);

  const handleReplay = useCallback(async () => {
    if (!latestReplayJobId) return;
    setReplayPhase("running");
    setReplayLogs([]);
    setReplayResult(null);
    setReplayError(null);
    const abort = new AbortController();
    replayAbortRef.current = abort;
    try {
      const res = await fetch(`/api/scrape/replay/${latestReplayJobId}/stream`, {
        signal: abort.signal,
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
          const data = JSON.parse(match[1]) as { event: string; message?: string; result?: ReplayResult; current?: number; total?: number };
          if (data.event === "done") {
            setReplayResult(data.result ?? {});
            setReplayPhase("done");
            return;
          } else if (data.event === "error") {
            throw new Error(data.message ?? "Replay error");
          } else {
            setReplayLogs(prev => [...prev, { event: data.event, message: data.message ?? data.event, current: data.current, total: data.total }]);
          }
        }
      }
      setReplayPhase("done");
    } catch (e) {
      if ((e as Error).name === "AbortError") { setReplayPhase("idle"); return; }
      setReplayError(e instanceof Error ? e.message : "Replay failed.");
      setReplayPhase("error");
    }
  }, [latestReplayJobId]);

  // ── Auto API Discovery ────────────────────────────────────────────────────
  const handleDiscoverApi = useCallback(async () => {
    const uniId = parseInt(selectedUni);
    if (!selectedUni || selectedUni === ALL || isNaN(uniId) || apiDiscStatus === "running") return;
    setApiDiscStatus("running");
    setApiDiscError(null);
    setApiDiscResult(null);
    setApiDiscJobId(null);
    try {
      const res = await fetch("/api/scrape/discover-api", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ uni_id: uniId }),
      });
      if (!res.ok) {
        const msg = await getFetchErrorMessage(res);
        setApiDiscError(msg || `Error ${res.status}`);
        setApiDiscStatus("error");
        return;
      }
      const data = await res.json();
      setApiDiscJobId(data.job_id);
    } catch (e) {
      setApiDiscError(String(e));
      setApiDiscStatus("error");
    }
  }, [selectedUni, apiDiscStatus]);

  // Poll API discovery job until done/error
  useEffect(() => {
    if (apiDiscStatus !== "running" || !apiDiscJobId) return;
    let cancelled = false;
    const poll = async () => {
      if (cancelled) return;
      try {
        const res = await fetch(`/api/scrape/discover-api/${apiDiscJobId}`, { cache: "no-store" });
        if (!res.ok) { setApiDiscStatus("error"); setApiDiscError(`Poll error ${res.status}`); return; }
        const data = await res.json() as ApiDiscResult;
        if (data.status === "done" || data.status === "error") {
          setApiDiscResult(data);
          setApiDiscStatus(data.status);
          if (data.status === "error") setApiDiscError(data.error || "Discovery failed");
        } else {
          if (!cancelled) apiDiscPollRef.current = window.setTimeout(poll, 3000);
        }
      } catch (e) {
        if (!cancelled) { setApiDiscStatus("error"); setApiDiscError(String(e)); }
      }
    };
    apiDiscPollRef.current = window.setTimeout(poll, 3000);
    return () => {
      cancelled = true;
      if (apiDiscPollRef.current) { clearTimeout(apiDiscPollRef.current); apiDiscPollRef.current = null; }
    };
  }, [apiDiscStatus, apiDiscJobId]);

  // ── Apply API config ──────────────────────────────────────────────────────
  const handleApplyApiConfig = useCallback(async (idx: number) => {
    if (!apiDiscJobId) return;
    setApplyStates(prev => ({ ...prev, [idx]: { status: "applying" } }));
    try {
      const res = await fetch(`/api/scrape/discover-api/${apiDiscJobId}/apply`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ candidate_index: idx }),
      });
      const data = await res.json();
      if (data.ok) {
        setApplyStates(prev => ({ ...prev, [idx]: { status: "applied", slug: data.slug } }));
      } else {
        setApplyStates(prev => ({ ...prev, [idx]: { status: "error", error: data.error || "Apply failed" } }));
      }
    } catch (e) {
      setApplyStates(prev => ({ ...prev, [idx]: { status: "error", error: String(e) } }));
    }
  }, [apiDiscJobId]);

  const handleSmokeTest = useCallback(async (idx: number) => {
    if (!apiDiscJobId) return;
    setApplyStates(prev => ({ ...prev, [idx]: { ...(prev[idx] ?? { status: "idle" }), status: "smoke-running" } }));
    try {
      const res = await fetch(`/api/scrape/discover-api/${apiDiscJobId}/smoke-test`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({ candidate_index: idx }),
      });
      const data = await res.json();
      setApplyStates(prev => ({
        ...prev,
        [idx]: {
          ...(prev[idx] ?? { status: "idle" }),
          status: data.ok ? "smoke-done" : "smoke-error",
          smokeResult: data,
          error: !data.ok ? (data.error ?? "Smoke test failed") : undefined,
        },
      }));
    } catch (e) {
      setApplyStates(prev => ({
        ...prev,
        [idx]: { ...(prev[idx] ?? { status: "idle" }), status: "smoke-error", error: String(e) },
      }));
    }
  }, [apiDiscJobId]);

  // Fetch latest replay-ready job when university selection changes
  useEffect(() => {
    if (!selectedUni || selectedUni === ALL) {
      setLatestReplayJobId(null);
      return;
    }
    const uniId = Number(selectedUni);
    if (isNaN(uniId)) { setLatestReplayJobId(null); return; }
    let cancelled = false;
    fetch(`/api/scrape/history?limit=5&university_id=${uniId}`)
      .then(r => r.ok ? r.json() : null)
      .then((data: { runs?: Array<{ runtimeJobId: string; snapshotCount: number }> } | null) => {
        if (cancelled) return;
        const job = data?.runs?.find(r => (r.snapshotCount ?? 0) > 0);
        setLatestReplayJobId(job?.runtimeJobId ?? null);
      })
      .catch(() => { if (!cancelled) setLatestReplayJobId(null); });
    return () => { cancelled = true; };
  }, [selectedUni]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (shouldShowScrapeDiagnostics(completedJobId, phase) && urlFilterWarning && urlFilterWarning.kind !== "category_pages" && repairCandidates === null && !repairLoading) {
      setRepairLoading(true);
      fetch(`/api/scrape/jobs/${completedJobId}/auto-repair-candidates`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
      })
        .then(r => r.ok ? r.json() : null)
        .then(data => { if (data?.ok) setRepairCandidates(data.candidates || []); })
        .catch(() => {})
        .finally(() => setRepairLoading(false));
    }
  }, [phase, urlFilterWarning, completedJobId]); // eslint-disable-line react-hooks/exhaustive-deps

  // A card can be reused for a different history job. Do not leave repair
  // evidence from the previous job visible while the new job hydrates.
  useEffect(() => {
    if (repairJobIdentityRef.current === completedJobId) return;
    repairJobIdentityRef.current = completedJobId;
    ++aiRepairRequestRef.current;
    liveAiRepairSessionIdRef.current = null;
    setAiRepairPolling(false);
    setAiRepairSession(null);
    setAiRepairRuns([]);
    setSelectedAiRepairRunId(null);
    setAiRepairJobId(null);
    setShowAiRepairLog(false);
    setAiRepairViewKind(null);
  }, [completedJobId]);

  // Poll AI repair session status every 2.5 s while the loop is running
  useEffect(() => {
    const statusJobId = aiRepairJobId ?? completedJobId;
    if (!aiRepairPolling || !statusJobId) return;
    const poll = async () => {
      const requestId = ++aiRepairRequestRef.current;
      try {
        const res = await fetch(`/api/scrape/jobs/${statusJobId}/ai-repair-status`, {
          credentials: "include",
          cache: "no-store",
        });
        if (res.ok) {
          const data = await readResponseJson<AIRepairSession>(res);
          if (data && requestId === aiRepairRequestRef.current) {
            const runs = data.runs ?? [data];
            const liveSessionId = liveAiRepairSessionIdRef.current;
            // A status response can have been produced before a just-started
            // retry was committed. Never let that older payload replace the
            // new session selected from the POST response.
            if (liveSessionId && (!Array.isArray(runs) || !runs.some(run => run?.session_id === liveSessionId))) {
              return;
            }
            if (!repairStatusHasValidRuns(data)) {
              setAiRepairPolling(false);
              toast({ title: "Repair progress unavailable", description: "The server returned incomplete progress. The last result was kept unchanged.", variant: "destructive" });
              return;
            }
            setAiRepairRuns(runs);
            setSelectedAiRepairRunId(current =>
              liveSessionId && runs.some(run => run.session_id === liveSessionId)
                ? liveSessionId
                : current && runs.some(run => run.session_id === current) ? current : data.session_id
            );
            const autonomousPhase = data.autonomous?.phase;
            const autonomousActive = data.autonomous?.enabled && (
              autonomousPhase === "queued"
              || autonomousPhase === "live_probe"
              || autonomousPhase === "repairing"
              || autonomousPhase === "validating"
              || autonomousPhase === "verification_queued"
              || autonomousPhase === "verifying"
              || autonomousPhase === "recovering"
              || data.autonomous.discovery_repair?.status === "queued"
              || data.autonomous.discovery_repair?.status === "running"
            );
            if (!autonomousActive && (data.status === "completed" || data.status === "failed")) {
              setAiRepairPolling(false);
            }
          }
        }
      } catch { /* ignore transient errors */ }
    };
    poll(); // immediate first fetch
    const id = setInterval(poll, 2500);
    return () => clearInterval(id);
  }, [aiRepairPolling, aiRepairJobId, completedJobId]); // eslint-disable-line react-hooks/exhaustive-deps

  // Hydrate completed repair evidence when an older scrape-history card opens.
  useEffect(() => {
    if (!completedJobId || aiRepairPolling) return;
    let cancelled = false;
    const requestId = ++aiRepairRequestRef.current;
    fetch(`/api/scrape/jobs/${completedJobId}/ai-repair-status`, {
      credentials: "include",
      cache: "no-store",
    })
      .then(res => res.ok ? readResponseJson<AIRepairSession>(res) : null)
      .then(data => {
        if (!cancelled && requestId === aiRepairRequestRef.current && data && data.status !== "not_started") {
          if (!repairStatusHasValidRuns(data)) {
            toast({ title: "Repair history unavailable", description: "The server returned an incomplete repair result.", variant: "destructive" });
            return;
          }
          const runs = data.runs ?? [data];
          setAiRepairRuns(runs);
          setSelectedAiRepairRunId(current =>
            current && runs.some(run => run.session_id === current) ? current : data.session_id
          );
          setAiRepairJobId(data.job_id || completedJobId);
          setShowAiRepairLog(true);
           const autonomousPhase = data.autonomous?.phase;
           const autonomousActive = data.autonomous?.enabled && (
             autonomousPhase === "queued"
             || autonomousPhase === "live_probe"
             || autonomousPhase === "repairing"
             || autonomousPhase === "validating"
             || autonomousPhase === "verification_queued"
             || autonomousPhase === "verifying"
             || autonomousPhase === "recovering"
              || data.autonomous.discovery_repair?.status === "queued"
              || data.autonomous.discovery_repair?.status === "running"
           );
           if (autonomousActive || data.status === "queued" || data.status === "starting" || data.status === "running") {
            liveAiRepairSessionIdRef.current = data.session_id;
            setAiRepairViewKind("live");
            setAiRepairPolling(true);
           } else {
            setAiRepairViewKind("saved");
          }
        }
      })
      .catch(() => {});
    return () => { cancelled = true; };
  }, [completedJobId, aiRepairPolling]);

  const handleValidateRepairFix = useCallback(async (candidate: RepairCandidateData) => {
    if (!completedJobId) return;
    setValidateLoading(true);
    try {
      const patch = (candidate.recipe_patch as Record<string, Record<string, unknown>>)?.discovery || {};
      const droppedUrls = urlFilterWarning?.droppedSample || [];
      const res = await fetch(`/api/scrape/jobs/${completedJobId}/simulate-fix`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({
          allow_url_patterns: (patch.allow_url_patterns as string[]) || [],
          block_url_patterns: (patch.block_url_patterns as string[]) || [],
          dropped_urls: droppedUrls,
        }),
      });
      const data = await res.json();
      if (data.ok) setValidateResult({ before: data.before, after: data.after, total: data.total, sample_rescued: data.sample_rescued });
    } catch { /* ignore */ } finally {
      setValidateLoading(false);
    }
  }, [completedJobId, urlFilterWarning]);

  const handleApplyRepairFix = useCallback(async (candidate: RepairCandidateData) => {
    if (!completedJobId) return;
    setApplyingRepairFix(true);
    try {
      const res = await fetch(`/api/scrape/jobs/${completedJobId}/apply-fix`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({
          config_patch: candidate.recipe_patch,
          expected_filter_config: candidate.expected_filter_config,
          expected_filter_config_fingerprint: candidate.expected_filter_config_fingerprint,
        }),
      });
      const data = await res.json();
      if (data.ok) setRepairFixApplied(true);
    } catch { /* ignore */ } finally {
      setApplyingRepairFix(false);
    }
  }, [completedJobId]);

  const handleCopyLogs = useCallback(() => {
    const text = logs.map(l => l.message || l.event).join("\n");
    navigator.clipboard.writeText(text).then(() => {
      setCopiedLogs(true);
      setTimeout(() => setCopiedLogs(false), 2000);
    });
  }, [logs]);

  const handleTestUrlFilter = useCallback(async (jobId: string) => {
    const lines = urlTestInput.split("\n").map(l => l.trim()).filter(Boolean);
    if (!lines.length) return;
    setUrlTestLoading(true);
    setUrlTestError(null);
    setUrlTestResults(null);
    try {
      const res = await fetch(`/api/scrape/jobs/${jobId}/test-url-filter`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ urls: lines }),
      });
      if (!res.ok) {
        const msg = await getFetchErrorMessage(res);
        setUrlTestError(msg || `Error ${res.status}`);
        return;
      }
      const data = await readResponseJson<{ ok: boolean; results: UrlTestResult[]; summary: UrlTestSummary; error?: string }>(res);
      if (!data?.ok) {
        setUrlTestError(data?.error || "Unknown error");
      } else {
        setUrlTestResults({ results: data.results, summary: data.summary });
      }
    } catch (e) {
      setUrlTestError(String(e));
    } finally {
      setUrlTestLoading(false);
    }
  }, [urlTestInput]);

  const fetchDiagnose = useCallback(async (jobId: string) => {
    setDiagnoseLoading(true);
    setShowDiagnosePanel(true);
    try {
      const res = await fetch(`/api/scrape/jobs/${jobId}/diagnose`, {
        method: "POST",
        cache: "no-store",
        headers: { "Cache-Control": "no-cache" },
      });
      if (!res.ok) {
        const msg = await getFetchErrorMessage(res);
        setDiagnoseResult({ ok: false, job_id: jobId, error: msg || `Error ${res.status}` });
        return;
      }
      const data = await readResponseJson<DiagnoseResult>(res);
      setDiagnoseResult(data || null);
    } catch (e) {
      setDiagnoseResult({ ok: false, job_id: jobId, error: String(e) });
    } finally {
      setDiagnoseLoading(false);
    }
  }, []);

  const handleAiRepair = useCallback(async () => {
    if (!repairJobId) return;
    const previousSession = aiRepairSession;
    const previousSelection = selectedAiRepairRunId;
    const previousViewKind = aiRepairViewKind;
    const previousLiveSessionId = liveAiRepairSessionIdRef.current;
    const restorePreviousResult = () => {
      liveAiRepairSessionIdRef.current = previousLiveSessionId;
      setAiRepairSession(previousSession);
      setSelectedAiRepairRunId(previousSelection);
      setAiRepairViewKind(previousViewKind);
    };
    ++aiRepairRequestRef.current;
    // The existing terminal panel is saved evidence, not progress for this
    // click. Clear it immediately and wait for the server-created session.
    liveAiRepairSessionIdRef.current = null;
    setSelectedAiRepairRunId(null);
    setAiRepairSession(null);
    setAiRepairViewKind("live");
    setAiRepairLoading(true);
    setShowAiRepairLog(true);
    try {
      const res = await fetch(`/api/scrape/jobs/${repairJobId}/ai-repair`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        cache: "no-store",
      });
      if (!res.ok) {
        const errorData = await readResponseJson<{
          detail?: string;
          active_repair?: { job_id?: string; session_id?: string; status?: string };
        }>(res);
        const activeRepair = res.status === 409 ? activeRepairFromStartConflict(errorData) : null;
        if (activeRepair) {
          liveAiRepairSessionIdRef.current = activeRepair.sessionId;
          setAiRepairJobId(activeRepair.jobId);
          setSelectedAiRepairRunId(activeRepair.sessionId);
          setAiRepairPolling(true);
          toast({
            title: "Automatic repair already running",
            description: "Showing the existing repair’s live progress.",
          });
          return;
        }
        const msg = typeof errorData?.detail === "string" ? errorData.detail : `Error ${res.status}`;
        restorePreviousResult();
        toast({ title: "Automatic repair failed to start", description: msg, variant: "destructive" });
        return;
      }
      const data = await readResponseJson<
        Partial<AIRepairSession> & {
          session_id: string;
          status: AIRepairSession["status"];
          job_id: string;
        }
      >(res);
      if (data) {
        // Retain the legacy manual repair follow-up. The autonomous contract
        // supersedes this and owns its single verification scrape.
        aiRepairAutoRetryArmedRef.current = !data.autonomous?.enabled;
        liveAiRepairSessionIdRef.current = data.session_id;
        setAiRepairJobId(data.job_id || repairJobId);
        const queuedSession: AIRepairSession = {
          current_attempt: 0,
          attempts: [],
          final_verdict: null,
          uni_name: null,
          started_at: null,
          completed_at: null,
          error: null,
          ...data,
          session_id: data.session_id,
          job_id: data.job_id || repairJobId,
          status: data.status ?? "queued",
        };
        setAiRepairRuns(prev => [...prev.filter(run => run.session_id !== data.session_id), queuedSession]);
        setSelectedAiRepairRunId(data.session_id);
        setAiRepairSession(queuedSession);
        setAiRepairPolling(true);
      }
    } catch (e) {
      restorePreviousResult();
      toast({ title: "AI Repair error", description: String(e), variant: "destructive" });
    } finally {
      setAiRepairLoading(false);
    }
  }, [aiRepairSession, aiRepairViewKind, repairJobId, selectedAiRepairRunId, toast]);

  const applyFix = useCallback(async (
    jobId: string,
    patch: Record<string, unknown>,
    expectedFilterConfig?: FilterConfigSnapshot | null,
    expectedFilterFingerprint?: string | null,
  ) => {
    setApplyingFix(true);
    try {
      const res = await fetch(`/api/scrape/jobs/${jobId}/apply-fix`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({
          config_patch: patch,
          expected_filter_config: expectedFilterConfig,
          expected_filter_config_fingerprint: expectedFilterFingerprint,
        }),
      });
      if (!res.ok) {
        const msg = await getFetchErrorMessage(res);
        toast({
          title: "Apply fix failed",
          description: msg || `HTTP ${res.status}`,
          variant: "destructive",
        });
        return;
      }
      setFixApplied(true);
      toast({
        title: "Config saved",
        description: "Fix applied — validate with Test Discovery or re-run the scrape to confirm improvement.",
      });
    } catch (e) {
      toast({
        title: "Apply fix failed",
        description: String(e),
        variant: "destructive",
      });
    } finally {
      setApplyingFix(false);
    }
  }, [toast]);

  const fetchQualityData = useCallback(async (jobId: string) => {
    setQualityLoading(true);
    setQualityError(null);
    try {
      const res = await fetch(`/api/scrape/jobs/${jobId}/quality-actions`, {
        cache: "no-store", headers: { "Cache-Control": "no-cache" },
      });
      if (!res.ok) {
        const msg = await getFetchErrorMessage(res);
        setQualityError(msg || `Error ${res.status}`);
        return;
      }
      const data = await readResponseJson<QualityData>(res);
      if (data) setQualityData(data);
    } catch (e) {
      setQualityError(String(e));
    } finally {
      setQualityLoading(false);
    }
  }, []);

  // Refresh job-scoped data after an assistant action reaches a terminal
  // state. Only refetches derived counts/quality; never resets form state.
  const handleAssistantChanged = useCallback(() => {
    const jobId = completedJobId ?? activeJobId;
    if (!jobId) return;
    void fetchQualityData(jobId);
    pendingReviewCountJobRef.current = jobId;
    void fetch(`/api/scrape/staged/${encodeURIComponent(jobId)}?view=summary&scope=university`, {
      cache: "no-store", headers: { "Cache-Control": "no-cache" }, credentials: "include",
    })
      .then(async (response) => {
        if (!response.ok) return;
        const payload = await readResponseJson<unknown>(response);
        const count = countPendingReviewCourses(payload);
        if (count !== null && pendingReviewCountJobRef.current === jobId) {
          setPendingReviewCount(count);
          const runs = payload && typeof payload === "object" && !Array.isArray(payload) && Array.isArray((payload as { runBreakdown?: unknown[] }).runBreakdown)
            ? (payload as { runBreakdown: unknown[] }).runBreakdown.length
            : null;
          setPendingRunCount(runs);
        }
      })
      .catch(() => { /* keep previous count */ });
  }, [completedJobId, activeJobId, fetchQualityData]);

  const handleRunOptimizer = useCallback(async () => {
    if (!completedJobId || qualityStatus === "queued" || qualityStatus === "polling") return;
    setQualityStatus("queued");
    setQualityError(null);
    qualityTriggerTimeRef.current = Date.now();

    try {
      const res = await fetch(`/api/scrape/jobs/${completedJobId}/run-quality-optimizer`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
      });
      if (!res.ok) {
        const msg = await getFetchErrorMessage(res);
        setQualityError(msg || `Error ${res.status}`);
        setQualityStatus("idle");
        return;
      }
    } catch (e) {
      setQualityError(String(e));
      setQualityStatus("idle");
      return;
    }

    // ── Polling loop: check every 5s for up to 2 minutes ─────────────────
    setQualityStatus("polling");
    const triggerTime = qualityTriggerTimeRef.current;
    const POLL_INTERVAL = 5000;
    const MAX_WAIT_MS = 2 * 60 * 1000;
    let elapsed = 0;

    const poll = async () => {
      if (elapsed >= MAX_WAIT_MS) {
        setQualityStatus("done");
        setQualityError("Optimizer timed out — check back shortly or click Refresh.");
        return;
      }
      try {
        const r = await fetch(`/api/scrape/jobs/${completedJobId}/quality-actions`, {
          cache: "no-store", headers: { "Cache-Control": "no-cache" },
        });
        if (r.ok) {
          const data = await readResponseJson<QualityData>(r);
          if (data) {
            setQualityData(data);
            // Stop polling once a last_run with a timestamp newer than trigger appears.
            const ts = data.last_run?.timestamp;
            if (ts && new Date(ts).getTime() >= triggerTime - 5000) {
              setQualityStatus("done");
              return;
            }
          }
        }
      } catch { /* network blip — keep polling */ }

      elapsed += POLL_INTERVAL;
      qualityPollRef.current = window.setTimeout(poll, POLL_INTERVAL);
    };

    qualityPollRef.current = window.setTimeout(poll, POLL_INTERVAL);
  }, [completedJobId, qualityStatus, fetchQualityData]);

  // Auto-fetch quality data when job completes
  useEffect(() => {
    if (!completedJobId) return;
    // Small delay so the orchestrator has time to write _p7_last_run
    const t = setTimeout(() => fetchQualityData(completedJobId), 3000);
    return () => clearTimeout(t);
  }, [completedJobId, fetchQualityData]);

  const pollJobStatus = useCallback((jobId: string) => {
    if (pollRef.current) clearTimeout(pollRef.current);

    const schedule = (ms: number) => {
      pollRef.current = window.setTimeout(poll, ms);
    };

    const poll = async () => {
      if (pollInFlightRef.current) { schedule(POLL_BASE); return; }
      pollInFlightRef.current = true;
      try {
        const res = await fetch(`/api/scrape/status/${jobId}?since=${logIndexRef.current}`, {
          cache: "no-store", headers: { "Cache-Control": "no-cache" },
        });
        if (res.status === 304) { schedule(POLL_BASE); return; }
        if (!res.ok) {
          if (res.status === 404) { sessionStorage.removeItem(slotKey); setScraping(false); setPhase("error"); return; }
          pollFailRef.current += 1;
          schedule(Math.min(POLL_BASE * (pollFailRef.current + 1), POLL_MAX));
          return;
        }
        pollFailRef.current = 0;
        const data = await readResponseJson<{
          universityId?: number; universityName?: string; url?: string;
          startedAt?: string | null;
          fastMode?: boolean; fullCatalogueReviewOnly?: boolean;
          feePageUrl?: string | null; requirementsPageUrl?: string | null;
          logs?: ScrapeLog[]; logIndex?: number;
          status?: string; imported?: number; skipped?: number; errors?: number;
          reviewableCount?: number;
          browserRescueAttempted?: boolean;
          isContinuation?: boolean;
          unresolvedCount?: number | null;
          continuableUnresolvedCount?: number | null;
          exhaustedUnresolvedCount?: number | null;
          canContinueUnresolved?: boolean;
          targetedRetryDiagnostic?: TargetedRetryDiagnostic | null;
           provider_failure?: ProviderFailure | null;
          current?: number; total?: number; totalFound?: number;
        }>(res);
        if (!data) { schedule(POLL_BASE); return; }

        const serverStartMs = parseServerTimestampMs(data.startedAt);
        if (serverStartMs !== null) {
          setStartTime((prev) => (prev === null || Math.abs(prev - serverStartMs) > 2000 ? serverStartMs : prev));
          sessionStorage.setItem(startTimeKey, String(serverStartMs));
          setNow(Date.now());
        }

        if (data.status === "queued" || data.status === "running" || data.status === "awaiting_approval") {
          setJobStatus(data.status as "queued" | "running" | "awaiting_approval");
        }
        if (data.universityName) setUniName(data.universityName);
        if (data.universityId != null) setSelectedUni(String(data.universityId));
        if (data.url) setScrapeUrl(data.url);
        setBrowserRescueAttempted(Boolean(data.browserRescueAttempted));
        setIsContinuationJob(Boolean(data.isContinuation));
        setUnresolvedCount(
          typeof data.unresolvedCount === "number" ? data.unresolvedCount : null
        );
        setContinuableUnresolvedCount(
          typeof data.continuableUnresolvedCount === "number"
            ? data.continuableUnresolvedCount
            : null
        );
        setExhaustedUnresolvedCount(
          typeof data.exhaustedUnresolvedCount === "number"
            ? data.exhaustedUnresolvedCount
            : null
        );
        setTargetedRetryDiagnostic(data.targetedRetryDiagnostic ?? null);
         setProviderFailure(
           searchProviderAccessFailure(data.provider_failure, [...logs, ...(data.logs ?? [])]),
         );
        if (typeof data.fastMode === "boolean") setFastMode(data.fastMode);
        if (typeof data.fullCatalogueReviewOnly === "boolean") {
          setFullCatalogueReviewOnly(data.fullCatalogueReviewOnly);
          if (data.fullCatalogueReviewOnly) {
            setFastMode(false);
            setShowAdvanced(true);
          }
        }
        if (data.feePageUrl) {
          setFeePageUrl(data.feePageUrl);
          setShowAdvanced(true);
        }
        if (data.requirementsPageUrl) {
          setRequirementsPageUrl(data.requirementsPageUrl);
          setShowAdvanced(true);
        }
        if (data.logs && data.logs.length > 0) {
          setLogs((prev) => [...prev, ...data.logs!].slice(-MAX_LOGS));
          if (data.logIndex !== undefined) logIndexRef.current = data.logIndex;

          const progressLog = [...data.logs].reverse().find((l) => l.event === "progress" && l.total);
          if (progressLog) {
            const cur = progressLog.current ?? 0;
            setProgress({ current: cur, total: progressLog.total! });
            // Anchor extraction start to the server's earliest extraction/progress
            // log timestamp so every browser/tab computes the exact same ETA
            // instead of using local tab-open Date.now().
            const firstExtractLog = data.logs.find(
              (l) =>
                (l.event === "progress" && (l.current ?? 0) > 0) ||
                l.phase === "extract",
            );
            const serverExtractMs = parseServerTimestampMs(firstExtractLog?.createdAt);
            if (serverExtractMs !== null) {
              if (extractionStartRef.current === null || serverExtractMs < extractionStartRef.current) {
                extractionStartRef.current = serverExtractMs;
              }
            } else if (cur > 0 && extractionStartRef.current === null) {
              extractionStartRef.current = serverStartMs ?? Date.now();
            }
          }

          const rawUniSummary = (data as { universitySummary?: UniversitySummary | null }).universitySummary;
          if (rawUniSummary) {
            setUniversitySummary(rawUniSummary);
            if (rawUniSummary.fullDiscoveryPassed) {
              setUrlFilterWarning(prev => (prev?.kind === "category_pages" ? null : prev));
            }
          }
          const doneLog = data.logs.find((l) => l.event === "done");
          if (doneLog) {
            setResultSummary({
              imported: doneLog.imported ?? 0,
              skipped: doneLog.skipped ?? 0,
              errors: typeof data.errors === "number" ? data.errors : (doneLog.errors ?? 0),
            });
            setCompletedSkipReasons(doneLog.skip_reasons);
            // Capture granular category-landing rejection breakdown if present
            if (doneLog.skip_reasons) {
              const catKeys = Object.keys(doneLog.skip_reasons).filter(k => k.startsWith("category_landing_page_"));
              if (catKeys.length > 0) {
                setCategoryDiagnostics({
                  skipReasons: doneLog.skip_reasons,
                  skipReasonSamples: doneLog.skip_reason_samples ?? {},
                });
              }
            }
            // Capture pipeline optimisation savings if any skips fired
            if (doneLog.performance_savings) {
              setPerformanceSavings(doneLog.performance_savings);
            }
            // A discovery-stage filter can remove every URL before its
            // post-discovery counterpart emits a granular filter event. The
            // terminal pipeline stats are durable, so use them as a fallback
            // warning source for small all-filtered jobs as well.
            const pipeline = doneLog.pipeline_stats;
            if (
              pipeline
              && (pipeline.raw_discovered ?? 0) > 0
              && (pipeline.after_filter ?? 0) === 0
              && !onlyKnownExcludedUrls(pipeline.dropped_sample)
            ) {
              setUrlFilterWarning((previous) => previous ?? {
                kind: "high_drop_rate",
                ruleType: "unknown",
                dropPct: pipeline.filter_drop_pct ?? 100,
                dropped: pipeline.raw_discovered,
                kept: 0,
                droppedSample: pipeline.dropped_sample,
              });
            }
          }

          // Detect URL filter warnings in live log stream
          for (const l of data.logs) {
            // These are known separate online offerings, not evidence that
            // the campus-course whitelist needs to be relaxed.
            if (onlyKnownExcludedUrls(l.dropped_sample)) continue;
            if (l.kind === "category_pages_detected") {
              setUrlFilterWarning({
                kind: "category_pages",
                categoryPct: l.category_pct,
                categoryCount: l.category_count,
                totalKept: l.total_kept,
              });
            } else if (l.kind === "extract_allow_url_filter" && (l.drop_pct ?? 0) > 40) {
              setUrlFilterWarning((prev) => {
                if (prev?.kind === "category_pages") return prev;
                return {
                  kind: "high_drop_rate",
                  ruleType: "allow",
                  dropPct: l.drop_pct,
                  dropped: l.dropped,
                  kept: l.kept,
                  droppedSample: l.dropped_sample,
                };
              });
            } else if (l.kind === "extract_block_url_filter" && (l.drop_pct ?? 0) > 40) {
              setUrlFilterWarning((prev) => {
                if (prev?.kind === "category_pages") return prev;
                return {
                  kind: "high_drop_rate",
                  ruleType: "block",
                  dropPct: l.drop_pct,
                  dropped: l.dropped,
                  kept: l.kept,
                  droppedSample: l.dropped_sample,
                  patternBreakdown: l.pattern_breakdown,
                };
              });
            } else if (l.kind === "extract_must_contain_filter" && (l.drop_pct ?? 0) > 40) {
              setUrlFilterWarning((prev) => {
                if (prev?.kind === "category_pages") return prev;
                return {
                  kind: "high_drop_rate",
                  ruleType: "must_contain",
                  dropPct: l.drop_pct,
                  dropped: l.dropped,
                  kept: l.kept,
                  droppedSample: l.dropped_sample,
                };
              });
            } else if (l.kind === "extract_course_detail_filter" && (l.drop_pct ?? 0) > 40) {
              setUrlFilterWarning((prev) => {
                if (prev?.kind === "category_pages") return prev;
                return {
                  kind: "high_drop_rate",
                  ruleType: "course_detail",
                  dropPct: l.drop_pct,
                  dropped: l.dropped,
                  kept: l.kept,
                  droppedSample: l.dropped_sample,
                };
              });
            }
          }
        }

        // The runtime row is authoritative and is returned on every poll,
        // including reconnect polls that request only logs after a high
        // sequence number. Keep the visible counter aligned with it rather
        // than depending on whether this response happened to include the
        // latest progress event.
        const statusProgress = runtimeProgressFromStatus(data);
        if (statusProgress) {
          setProgress(statusProgress);
          setUrlFilterWarning((previous) => {
            if (
              previous?.kind === "category_pages"
              && isCategoryPageWarningStale(previous.totalKept, statusProgress.total)
            ) {
              return null;
            }
            return previous;
          });
          if (statusProgress.current > 0 && extractionStartRef.current === null) {
            extractionStartRef.current = Date.now();
          }
        }

        const rawUniSummary = (data as { universitySummary?: UniversitySummary | null }).universitySummary;
        if (rawUniSummary) {
          setUniversitySummary(rawUniSummary);
          if (rawUniSummary.fullDiscoveryPassed) {
            setUrlFilterWarning((prev) => (prev?.kind === "category_pages" ? null : prev));
          }
        }

        const rawFailedUrls = (data as { failedUrls?: Array<{ url: string; reason: string; detail?: string; courseName?: string }> }).failedUrls;
        if (Array.isArray(rawFailedUrls)) {
          setFailedUrls(rawFailedUrls);
        }
        const rawAutoDiag = (data as { autoRetryDiagnosis?: { summary: string; remainingCount: number } | null }).autoRetryDiagnosis;
        setAutoRetryDiagnosis(rawAutoDiag ?? null);

        if (typeof data.reviewableCount === "number") {
          setResultSummary((previous) => ({
            imported: data.reviewableCount ?? previous?.imported ?? data.imported ?? 0,
            skipped: data.skipped ?? previous?.skipped ?? 0,
            errors: data.errors ?? previous?.errors ?? 0,
          }));
        }

        // Auto-approve the "awaiting_approval" gate so bulk fetch proceeds without manual confirmation
        if (data.status === "awaiting_approval") {
          fetch(`/api/scrape/approve/${jobId}`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ proceed: true }),
          }).catch(() => {});
        }

        const terminal = data.status && !["queued", "running", "awaiting_approval"].includes(data.status);
        if (terminal) {
          sessionStorage.removeItem(slotKey);
          sessionStorage.removeItem(startTimeKey);
          // A reconnect can poll after the one-off DONE event was already
          // consumed. The status endpoint still includes final counters, so use
          // them as a durable fallback for the completion card and Review button.
          if (!data.logs?.some((l) => l.event === "done")) {
            setResultSummary({
              imported: data.reviewableCount ?? data.imported ?? 0,
              skipped: data.skipped ?? 0,
              errors: data.errors ?? 0,
            });
          }
          setScraping(false);
          setStopping(false);
          setCompletedJobId(jobId);
          // The completion counter is total staged, but the Review action opens
          // the pending-only endpoint. Fetch that endpoint now so its button
          // count always matches the review table rather than overstating work.
          pendingReviewCountJobRef.current = jobId;
          setPendingReviewCount(null);
          setPendingRunCount(null);
          void fetch(`/api/scrape/staged/${encodeURIComponent(jobId)}?view=summary&scope=university`, {
            cache: "no-store",
            headers: { "Cache-Control": "no-cache" },
          })
            .then(async (response) => {
              if (!response.ok) return;
              const payload = await readResponseJson<unknown>(response);
              const count = countPendingReviewCourses(payload);
              if (count !== null && pendingReviewCountJobRef.current === jobId) {
                setPendingReviewCount(count);
                const runs = payload && typeof payload === "object" && !Array.isArray(payload) && Array.isArray((payload as { runBreakdown?: unknown[] }).runBreakdown)
                  ? (payload as { runBreakdown: unknown[] }).runBreakdown.length
                  : null;
                setPendingRunCount(runs);
              }
            })
            .catch(() => {
              // Keep the label generic if the count request is interrupted.
            });
          const hasCumulativeReview = (data.reviewableCount ?? 0) > 0;
          setPhase(
            ["completed", "completed_with_errors", "completed_with_warnings"].includes(data.status ?? "")
              || hasCumulativeReview
              ? "done"
              : "error",
          );
          if (pollRef.current) clearTimeout(pollRef.current);
          return;
        }
      } finally {
        pollInFlightRef.current = false;
      }
      schedule(POLL_BASE);
    };

    logIndexRef.current = 0;
    pollFailRef.current = 0;
    void poll();
  }, [slotKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const handleStart = useCallback(async (options?: {
    fullCatalogueReviewOnly?: boolean;
    fastMode?: boolean;
  }) => {
    if (submittingRef.current || scraping) return;
    submittingRef.current = true;

    const reviewOnly = options?.fullCatalogueReviewOnly ?? fullCatalogueReviewOnly;
    const useFastMode = options?.fastMode ?? fastMode;
    const url = scrapeUrl.trim();
    if (!url) { submittingRef.current = false; return; }

    const body: Record<string, unknown> = { url };
    if (selectedUni && selectedUni !== ALL) {
      body.universityId = parseInt(selectedUni);
    } else {
      if (!newUniName.trim()) {
        setLogs([{ event: "error", message: "University Name is required." }]);
        setPhase("error"); submittingRef.current = false; return;
      }
      if (!newUniCountry.trim()) {
        setLogs([{ event: "error", message: "Country is required." }]);
        setPhase("error"); submittingRef.current = false; return;
      }
      if (!newUniCity.trim()) {
        setLogs([{ event: "error", message: "City is required." }]);
        setPhase("error"); submittingRef.current = false; return;
      }
      // Create uni first
      try {
        const cr = await fetch("/api/universities", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: newUniName.trim(), website: url, country: newUniCountry.trim(), city: newUniCity.trim() }),
        });
        if (cr.status === 409) {
          const d = await cr.json() as { detail?: { id?: number } };
          if (d?.detail?.id) body.universityId = d.detail.id;
        } else if (cr.ok) {
          const d = await cr.json() as { id?: number };
          if (d?.id) body.universityId = d.id;
        }
      } catch {}
    }
    if (feePageUrl.trim()) body.feePageUrl = feePageUrl.trim();
    if (requirementsPageUrl.trim()) body.requirementsPageUrl = requirementsPageUrl.trim();
    if (useFastMode || options?.fastMode === false) body.fastMode = useFastMode;
    body.fullCatalogueReviewOnly = reviewOnly;

    setFastMode(useFastMode);
    setFullCatalogueReviewOnly(reviewOnly);
    setScraping(true);
    setPhase("running");
    setLogs([]);
    setProgress(null);
    setResultSummary(null);
    setFailedUrls([]);
    setAutoRetryDiagnosis(null);
    setCompletedSkipReasons(undefined);
    setBrowserRescueAttempted(false);
    setIsContinuationJob(false);
    setUnresolvedCount(null);
    setContinuableUnresolvedCount(null);
    setExhaustedUnresolvedCount(null);
    setProviderFailure(null);
    setUrlFilterWarning(null);
    setRepairCandidates(null);
    setRepairFixApplied(false);
    setValidateResult(null);
    pendingReviewCountJobRef.current = null;
    setPendingReviewCount(null);
    setPerformanceSavings(null);
    extractionStartRef.current = null;
    const t0 = Date.now();
    setStartTime(t0);
    sessionStorage.setItem(startTimeKey, String(t0));
    submittingRef.current = false;

    try {
      const resp = await fetch("/api/scrape/start", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      if (!resp.ok) {
        const msg = await getFetchErrorMessage(resp);
        setScraping(false);
        setStartTime(null);
        sessionStorage.removeItem(startTimeKey);
        if (isConfigurationWaitingResponse(resp.status, msg)) {
          setLogs([{ event: "status", message: msg }]);
          setPhase("waiting");
        } else {
          setLogs([{ event: "error", message: msg }]);
          setPhase("error");
        }
        return;
      }
      const data = await readResponseJson<{ jobId: string }>(resp);
      if (!data?.jobId) {
        setLogs([{ event: "error", message: "Server did not return a job ID." }]); setScraping(false); setPhase("error"); return;
      }
      setActiveJobId(data.jobId);
      sessionStorage.setItem(slotKey, data.jobId);
      pollJobStatus(data.jobId);
    } catch (e) {
      setLogs([{ event: "error", message: String(e) }]); setScraping(false); setPhase("error");
    }
  }, [scraping, scrapeUrl, selectedUni, newUniName, newUniCountry, newUniCity, feePageUrl, requirementsPageUrl, fastMode, fullCatalogueReviewOnly, pollJobStatus, slotKey, startTimeKey]);

  // Compatibility for repair sessions created by older workers. New
  // autonomous sessions enqueue and poll their own bounded verification job,
  // so launching a scrape here would create a duplicate.
  useEffect(() => {
    if (!aiRepairAutoRetryArmedRef.current || aiRepairSession?.status !== "completed") return;
    if (aiRepairSession.autonomous?.enabled) {
      aiRepairAutoRetryArmedRef.current = false;
      return;
    }
    const urlAttempt = [...(aiRepairSession.attempts || [])]
      .reverse()
      .find(attempt => (attempt.total_test_urls ?? 0) > 0);
    if (!urlAttempt) return;
    const total = urlAttempt.total_test_urls ?? 0;
    const passing = urlAttempt.after_pass_count ?? 0;
    aiRepairAutoRetryArmedRef.current = false;
    if (passing < Math.ceil(total * 0.5)) return;
    toast({
      title: "URL filter repaired",
      description: `Validation passed ${passing}/${total} known course URLs. Starting a verification scrape now.`,
    });
    void handleStart();
  }, [aiRepairSession, handleStart, toast]);

  const handleStop = useCallback(async () => {
    if (!activeJobId) return;
    setStopping(true);
    // Cancel the poll first so it cannot race the explicit interrupted state.
    // Keep the job ID, URL, progress, and logs: the operator can continue this
    // scrape and the backend will skip URLs already saved by the stopped job.
    if (pollRef.current) { clearTimeout(pollRef.current); pollRef.current = null; }
    pollInFlightRef.current = false;
    pollFailRef.current = 0;
    logIndexRef.current = 0;
    try {
      const response = await fetch(`/api/scrape/stop/${activeJobId}`, { method: "POST" });
      if (!response.ok) throw new Error(await getFetchErrorMessage(response));
      setScraping(false);
      setStopping(false);
      setJobStatus(null);
      setPhase("error");
      setLogs((previous) => [
        ...previous,
        {
          event: "stopped",
          message: "Scrape stopped. Click Continue to resume from the courses already saved.",
        },
      ].slice(-MAX_LOGS));
    } catch (error) {
      setStopping(false);
      setLogs((previous) => [
        ...previous,
        { event: "error", message: `Could not stop scrape: ${String(error)}` },
      ].slice(-MAX_LOGS));
      setScraping(true);
      setPhase("running");
      pollJobStatus(activeJobId);
    }
  }, [activeJobId, pollJobStatus]);

  const handleContinueUnresolved = useCallback(async (enableBrowserRescue = false) => {
    if (!completedJobId || continuingUnresolved) return;
    setContinuingUnresolved(true);
    try {
      const query = enableBrowserRescue ? "?enableBrowserRescue=true" : "";
      const response = await fetch(`/api/scrape/history/${completedJobId}/continue${query}`, {
        method: "POST",
        credentials: "include",
      });
      if (!response.ok) throw new Error(await getFetchErrorMessage(response));
      const data = await readResponseJson<{ jobId: string }>(response);
      if (!data?.jobId) throw new Error("Server did not return a job ID.");

      const t0 = Date.now();
      setActiveJobId(data.jobId);
      setCompletedJobId(null);
      setBrowserRescueAttempted(enableBrowserRescue);
      setIsContinuationJob(true);
      setUnresolvedCount(null);
      setContinuableUnresolvedCount(null);
      setExhaustedUnresolvedCount(null);
      // Keep the completed parent's staged count visible until the child
      // status poll returns its cumulative reviewableCount. Clearing this made
      // a continuation appear to have lost all data and briefly show zero.
      setCompletedSkipReasons(undefined);
      pendingReviewCountJobRef.current = null;
      setPendingReviewCount(null);
      setPerformanceSavings(null);
      setProgress(null);
      extractionStartRef.current = null;
      setStartTime(t0);
      // A continuation uses a separate runtime job internally so retries remain
      // auditable, but it is one operator workflow. Keep the completed parent
      // log visible and append the child job below a clear separator instead of
      // making the card look like an unrelated brand-new scrape.
      setLogs((previous) => [
        ...previous,
        {
          event: "status",
          message:
            `══ ${enableBrowserRescue ? "BROWSER RESCUE ENABLED — " : ""}CONTINUING ` +
            "UNRESOLVED COURSES " +
            `FROM ${completedJobId} AS ${data.jobId} ══`,
        },
      ].slice(-MAX_LOGS));
      setScraping(true);
      setPhase("running");
      sessionStorage.setItem(slotKey, data.jobId);
      sessionStorage.setItem(startTimeKey, String(t0));
      pollJobStatus(data.jobId);
    } catch (error) {
      toast({
        title: "Could not continue scrape",
        description: String(error),
        variant: "destructive",
      });
    } finally {
      setContinuingUnresolved(false);
    }
  }, [completedJobId, continuingUnresolved, pollJobStatus, slotKey, startTimeKey, toast]);

  const handleRecoverSkipped = useCallback(async () => {
    if (!completedJobId || recoveringSkipped) return;
    const universityId = Number.parseInt(selectedUni, 10);
    const url = scrapeUrl.trim();
    if (!Number.isFinite(universityId) || universityId <= 0 || !url) {
      toast({
        title: "Could not recover skipped courses",
        description: "Select the university and confirm its course listing URL first.",
        variant: "destructive",
      });
      return;
    }

    setRecoveringSkipped(true);
    try {
      const response = await fetch("/api/scrape/start", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          url,
          universityId,
          fastMode: false,
          forceDiscovery: true,
        }),
      });
      if (!response.ok) throw new Error(await getFetchErrorMessage(response));
      const data = await readResponseJson<{ jobId: string; status?: string; reused?: boolean }>(response);
      if (!data?.jobId) throw new Error("Server did not return a job ID.");
      if (data.reused) {
        toast({
          title: "University scrape already running",
          description:
            `Recovery was not started because ${data.jobId} is already ${data.status ?? "active"}.`,
        });
        return;
      }

      const previousJobId = completedJobId;
      const skippedCount = resultSummary?.skipped ?? 0;
      const t0 = Date.now();
      setActiveJobId(data.jobId);
      setCompletedJobId(null);
      setResultSummary(null);
    setFailedUrls([]);
    setAutoRetryDiagnosis(null);
      setCompletedSkipReasons(undefined);
      pendingReviewCountJobRef.current = null;
      setPendingReviewCount(null);
      setPerformanceSavings(null);
      setProgress(null);
      extractionStartRef.current = null;
      setStartTime(t0);
      setLogs((previous) => [
        ...previous,
        {
          event: "status",
          message:
            `══ RECOVERING ${skippedCount} SKIPPED COURSE${skippedCount === 1 ? "" : "S"} ` +
            `FROM ${previousJobId} AS ${data.jobId} — FRESH DISCOVERY, LATEST SAFETY RULES ══`,
        },
      ].slice(-MAX_LOGS));
      setScraping(true);
      setPhase("running");
      sessionStorage.setItem(slotKey, data.jobId);
      sessionStorage.setItem(startTimeKey, String(t0));
      pollJobStatus(data.jobId);
    } catch (error) {
      toast({
        title: "Could not recover skipped courses",
        description: String(error),
        variant: "destructive",
      });
    } finally {
      setRecoveringSkipped(false);
    }
  }, [
    completedJobId,
    pollJobStatus,
    recoveringSkipped,
    resultSummary?.skipped,
    scrapeUrl,
    selectedUni,
    slotKey,
    startTimeKey,
    toast,
  ]);

  // Force-reset when the parent's "Cancel All" fires (forceResetKey increments)
  useEffect(() => {
    if (!forceResetKey) return;
    resetToIdle();
  }, [forceResetKey, resetToIdle]);

  // Auto-fill URL when university is selected
  useEffect(() => {
    if (!selectedUni || selectedUni === ALL) return;
    const uni = universities.find((u) => String(u.id) === selectedUni);
    if (uni) {
      if (uni.scrapeUrl) setScrapeUrl(uni.scrapeUrl);
      if (uni.feePageUrl) { setFeePageUrl(uni.feePageUrl); setShowAdvanced(true); }
      if (uni.requirementsPageUrl) { setRequirementsPageUrl(uni.requirementsPageUrl); setShowAdvanced(true); }
    }
  }, [selectedUni, universities]);

  // When done, notify parent
  useEffect(() => {
    if (phase === "done" && completedJobId) {
      onReviewReady(completedJobId, uniName);
    }
  }, [phase, completedJobId, uniName, onReviewReady]);

  const latestProgressLog = logs.slice().reverse().find((l) => l.event === "progress" && l.total);
  const progressLog = progress
    ? { event: "progress", current: progress.current, total: progress.total }
    : latestProgressLog;
  const elapsed = startTime ? fmt(now - startTime) : null;
  const completedWithExtractionErrors = hasCompletedExtractionErrors(phase, resultSummary);

  // ── Render ────────────────────────────────────────────────────────────────
  const replayUniName = universities.find(u => String(u.id) === selectedUni)?.name ?? uniName;

  return (
    <div className={`relative flex flex-col rounded-xl border bg-white shadow-sm overflow-hidden ${
      replayPhase === "running" ? "border-emerald-300 shadow-emerald-50" :
      replayPhase === "done"    ? "border-emerald-200 shadow-emerald-50" :
      replayPhase === "error"   ? "border-red-200" :
      phase === "running" && jobStatus === "queued" ? "border-amber-300 shadow-amber-50" :
      phase === "running" ? "border-blue-300 shadow-blue-100" :
      phase === "waiting" ? "border-amber-300 shadow-amber-50" :
      completedWithExtractionErrors ? "border-amber-300 shadow-amber-50" :
      phase === "done"    ? "border-green-300 shadow-green-50" :
      phase === "error"   ? "border-red-200"  : "border-gray-200"
    }`}>
      {/* Header */}
      <div className={`flex items-center justify-between px-4 py-2.5 border-b text-sm font-medium ${
        replayPhase === "running" ? "bg-emerald-50 border-emerald-200 text-emerald-800" :
        replayPhase === "done"    ? "bg-emerald-50 border-emerald-200 text-emerald-800" :
        replayPhase === "error"   ? "bg-red-50 border-red-200 text-red-700" :
        phase === "running" && jobStatus === "queued" ? "bg-amber-50 border-amber-200 text-amber-800" :
        phase === "running" ? "bg-blue-50 border-blue-200 text-blue-800" :
        phase === "waiting" ? "bg-amber-50 border-amber-200 text-amber-800" :
        completedWithExtractionErrors ? "bg-amber-50 border-amber-200 text-amber-900" :
        phase === "done"    ? "bg-green-50 border-green-200 text-green-800" :
        phase === "error"   ? "bg-red-50 border-red-200 text-red-700" : "bg-gray-50 border-gray-200 text-gray-700"
      }`}>
        <div className="flex items-center gap-2">
          {replayPhase === "running" && <RotateCcw className="w-3.5 h-3.5 animate-spin" />}
          {replayPhase === "done"    && <CheckCircle2 className="w-3.5 h-3.5" />}
          {replayPhase === "error"   && <AlertCircle className="w-3.5 h-3.5" />}
          {replayPhase === "idle" && phase === "running" && jobStatus === "queued" && <span className="text-base leading-none">⏳</span>}
          {replayPhase === "idle" && phase === "running" && jobStatus !== "queued" && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
          {replayPhase === "idle" && phase === "waiting" && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
          {replayPhase === "idle" && phase === "done" && (
            completedWithExtractionErrors
              ? <AlertTriangle className="w-3.5 h-3.5" />
              : <CheckCircle2 className="w-3.5 h-3.5" />
          )}
          {replayPhase === "idle" && phase === "error" && <AlertCircle className="w-3.5 h-3.5" />}
          <span>
            {replayPhase === "running" && (replayUniName ? `${replayUniName} — Replaying` : `Slot ${slotIndex + 1} — Replaying`)}
            {replayPhase === "done"    && (replayUniName ? `${replayUniName} — Replay done` : `Slot ${slotIndex + 1} — Replay done`)}
            {replayPhase === "error"   && (replayUniName ? `${replayUniName} — Replay error` : `Slot ${slotIndex + 1} — Replay error`)}
            {replayPhase === "idle" && phase === "idle"    && `Slot ${slotIndex + 1}`}
            {replayPhase === "idle" && phase === "running" && jobStatus === "queued" && (uniName ? `${uniName} — Queued` : `Slot ${slotIndex + 1} — Queued`)}
            {replayPhase === "idle" && phase === "running" && jobStatus !== "queued" && (uniName || `Slot ${slotIndex + 1} — Running`)}
            {replayPhase === "idle" && phase === "waiting" && (uniName ? `${uniName} — Waiting for configuration` : `Slot ${slotIndex + 1} — Waiting for configuration`)}
            {replayPhase === "idle" && phase === "done" && (
              completedWithExtractionErrors
                ? `${uniName || `Slot ${slotIndex + 1}`} — Completed with errors`
                : (uniName || `Slot ${slotIndex + 1} — Done`)
            )}
            {replayPhase === "idle" && phase === "error"   && (uniName || `Slot ${slotIndex + 1} — Error`)}
          </span>
          {replayPhase === "running" && (
            <span className="text-xs font-normal tabular-nums text-emerald-500">({replayElapsed}s)</span>
          )}
          {replayPhase === "idle" && elapsed && phase === "running" && (
            <span className={`text-xs font-normal tabular-nums ${jobStatus === "queued" ? "text-amber-500" : "text-blue-500"}`}>({elapsed})</span>
          )}
          {replayPhase === "idle" && phase !== "idle" && fullCatalogueReviewOnly && (
            <Badge variant="outline" className="border-violet-300 bg-violet-50 text-violet-700 font-normal">
              Full catalogue review only
            </Badge>
          )}
        </div>
        <div className="flex items-center gap-1">
          {replayPhase !== "idle" && (
            <button onClick={resetReplay} className="p-1 rounded hover:bg-gray-200 text-gray-500 hover:text-gray-700" title="Back to idle">
              <X className="w-3.5 h-3.5" />
            </button>
          )}
          {replayPhase === "idle" && phase === "idle" && canRemove && (
            <button onClick={onRemove} className="p-1 rounded hover:bg-gray-200 text-gray-400 hover:text-gray-600">
              <X className="w-3.5 h-3.5" />
            </button>
          )}
          {replayPhase === "idle" && (phase === "waiting" || phase === "done" || phase === "error") && (
            <button onClick={resetToIdle} className="p-1 rounded hover:bg-gray-200 text-gray-500 hover:text-gray-700" title="New scrape">
              <RefreshCw className="w-3.5 h-3.5" />
            </button>
          )}
        </div>
      </div>

      {completedJobId && (
        <div id={`course-report-${slotIndex}`}>
          <TargetedRetryAllFilteredNotice
            diagnostic={targetedRetryDiagnostic}
            diagnosticId={completedJobId}
            onReportOfficialUrls={() => setCourseReportOpenRequest(value => value + 1)}
          />
          <CourseReport
            jobId={targetedRetryDiagnostic?.source_review_job_id ?? completedJobId}
            onReview={id => onReviewReady(id, uniName, true)}
            onStarted={onReportStarted}
            openRequest={courseReportOpenRequest}
            prefillCourses={providerFailure && scrapeUrl && !isAruOfficialScrapeUrl(scrapeUrl) ? [{
              courseName: "Official course catalogue",
              courseUrl: scrapeUrl,
              fields: ["other"],
              description: "Course discovery could not reach the catalogue. Please provide the official catalogue or course page so automatic recovery can retry.",
            }] : undefined}
          />
        </div>
      )}
      <div className="flex flex-col flex-1 p-4 gap-3">

        {/* ── IDLE: Configuration form ─────────────────────────────── */}
        {phase === "idle" && (
          <>
            <div>
              <label className="text-xs font-medium text-gray-500 mb-1 block">University</label>
              <UniPicker value={selectedUni} onChange={setSelectedUni} universities={universities} disabled={scraping} />
            </div>

            {/* New university fields */}
            {selectedUni === ALL && (
              <div className="grid grid-cols-1 gap-2">
                <Input placeholder="University Name" value={newUniName} onChange={(e) => setNewUniName(e.target.value)} className="h-8 text-sm" />
                <div className="grid grid-cols-2 gap-2">
                  <CountrySelect value={newUniCountry} onChange={setNewUniCountry} />
                  <Input placeholder="City" value={newUniCity} onChange={(e) => setNewUniCity(e.target.value)} className="h-8 text-sm" />
                </div>
              </div>
            )}

            <div>
              <label className="text-xs font-medium text-gray-500 mb-1 block">Scrape URL</label>
              <Input
                placeholder="https://university.edu/courses"
                value={scrapeUrl}
                onChange={(e) => setScrapeUrl(e.target.value)}
                className="h-8 text-sm bg-white"
              />
            </div>

            <div className="flex items-center gap-3">
              <label className="flex items-center gap-1.5 text-xs text-amber-800 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={fastMode}
                  disabled={fullCatalogueReviewOnly}
                  onChange={(e) => setFastMode(e.target.checked)}
                  className="accent-amber-600 disabled:cursor-not-allowed disabled:opacity-50"
                />
                Fast mode
              </label>
              <button
                type="button"
                onClick={() => setShowAdvanced((v) => !v)}
                className="flex items-center gap-1 text-xs text-gray-500 hover:text-gray-700"
              >
                <ChevronDown className={`w-3 h-3 transition-transform ${showAdvanced ? "rotate-180" : ""}`} />
                Advanced
              </button>
            </div>

            {showAdvanced && (
              <div className="space-y-3 pt-2 border-t border-gray-100">
                <label className="flex items-start gap-2 cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={fullCatalogueReviewOnly}
                    onChange={(event) => {
                      const checked = event.target.checked;
                      setFullCatalogueReviewOnly(checked);
                      if (checked) setFastMode(false);
                    }}
                    className="mt-0.5 accent-violet-600"
                  />
                  <span>
                    <span className="block text-xs font-medium text-gray-700">Full catalogue review only</span>
                    <span className="mt-0.5 block text-xs leading-relaxed text-gray-500">
                      Runs fresh discovery and extraction across the whole catalogue for review.
                      Preserves existing reviews and all pending and published courses; nothing is auto-published, removed, or repaired.
                    </span>
                  </span>
                </label>
                <div className="grid grid-cols-2 gap-2">
                  <div>
                    <label className="text-xs text-gray-500 mb-1 block">Fee Page URL</label>
                    <Input placeholder="https://…/fees" value={feePageUrl} onChange={(e) => setFeePageUrl(e.target.value)} className="h-8 text-xs" />
                  </div>
                  <div>
                    <label className="text-xs text-gray-500 mb-1 block">Requirements URL</label>
                    <Input placeholder="https://…/requirements" value={requirementsPageUrl} onChange={(e) => setRequirementsPageUrl(e.target.value)} className="h-8 text-xs" />
                  </div>
                </div>
              </div>
            )}

            <div className="flex gap-2 mt-1">
              <Button onClick={() => void handleStart()} disabled={!scrapeUrl.trim()} className="h-9 flex-1 bg-blue-600 hover:bg-blue-700">
                <Play className="w-4 h-4 mr-2" />Start Scrape
              </Button>
              {latestReplayJobId && (
                <Button
                  variant="outline"
                  onClick={handleReplay}
                  className="h-9 text-emerald-700 border-emerald-300 hover:bg-emerald-50"
                  title={`Replay latest snapshot: ${latestReplayJobId}`}
                >
                  <RotateCcw className="w-4 h-4 mr-2" />Replay
                </Button>
              )}
            </div>
          </>
        )}

        {/* ── REPLAYING: Inline log view ──────────────────────────────── */}
        {replayPhase !== "idle" && (
          <>
            <div
              ref={replayLogContainerRef}
              className="flex-1 min-h-[160px] max-h-[420px] overflow-y-auto bg-gray-950 rounded-lg p-2 font-mono text-[10px] leading-relaxed"
            >
              {replayLogs.length === 0 ? (
                <span className="text-gray-500">Starting replay…</span>
              ) : replayLogs.map((l, i) => (
                <div key={i} className={`${logColor(l.event)} break-words`}>
                  {l.event === "progress" && l.total != null
                    ? <><span className="text-gray-600">[{l.current}/{l.total}]</span> {l.message}</>
                    : l.message || l.event
                  }
                </div>
              ))}
            </div>

            {replayPhase === "running" && (
              <Button
                onClick={() => { replayAbortRef.current?.abort(); setReplayPhase("idle"); }}
                variant="outline"
                size="sm"
                className="w-full border-red-300 text-red-700 hover:bg-red-50"
              >
                <StopCircle className="w-3.5 h-3.5 mr-1.5" />Stop
              </Button>
            )}

            {replayPhase === "done" && (
              <div className="bg-emerald-50 border border-emerald-200 rounded-lg p-3 text-sm space-y-2">
                <p className="font-semibold text-emerald-800 flex items-center gap-1.5">
                  <CheckCircle2 className="w-4 h-4" />Replay complete
                </p>
                {replayResult && (
                  <div className="flex gap-4 text-xs text-emerald-700">
                    <span>Staged: <b>{replayResult.staged ?? replayResult.imported ?? "—"}</b></span>
                    <span>Errors: <b>{replayResult.errors ?? 0}</b></span>
                  </div>
                )}
                <Button size="sm" onClick={resetReplay} variant="outline" className="h-7 text-xs">
                  <RefreshCw className="w-3 h-3 mr-1.5" />Back
                </Button>
              </div>
            )}

            {replayPhase === "error" && (
              <div className="bg-red-50 border border-red-200 rounded-lg p-3 text-sm space-y-2">
                <p className="font-semibold text-red-700 flex items-center gap-1.5">
                  <AlertCircle className="w-4 h-4" />Replay error
                </p>
                <p className="text-xs text-red-600 break-words">{replayError}</p>
                <Button size="sm" onClick={resetReplay} variant="outline" className="h-7 text-xs">
                  <RefreshCw className="w-3 h-3 mr-1.5" />Back
                </Button>
              </div>
            )}
          </>
        )}

        {/* ── RUNNING / ERROR: Log view ─────────────────────────────── */}
        {replayPhase === "idle" && (phase === "running" || phase === "waiting" || phase === "error") && (
          <>
            {/* Progress bar */}
            {progressLog && progressLog.total ? (() => {
              const pct = ((progressLog.current ?? 0) / progressLog.total!) * 100;
              const allProcessed = (progressLog.current ?? 0) >= progressLog.total!;
              const extractionStart = extractionStartRef.current;
              const remaining = !allProcessed && extractionStart && (progressLog.current ?? 0) > 0
                ? fmt(((now - extractionStart) / (progressLog.current ?? 1)) * ((progressLog.total ?? 1) - (progressLog.current ?? 0)))
                : null;
              return (
                <div className="space-y-1">
                  <div className="flex justify-between text-xs text-gray-500">
                    <span>{allProcessed ? "Finalizing…" : liveScrapeStageLabel(logs)}</span>
                    <span className="tabular-nums">
                      {progressLog.current}/{progressLog.total}
                      {allProcessed
                        ? <span className="ml-2 text-amber-500 font-medium animate-pulse">all courses processed…</span>
                        : remaining && <span className="ml-2 text-blue-500 font-medium">~{remaining} left</span>
                      }
                    </span>
                  </div>
                  <div className="h-1.5 bg-gray-100 rounded-full overflow-hidden">
                    <div className="h-full bg-blue-500 rounded-full transition-all" style={{ width: `${pct}%` }} />
                  </div>
                </div>
              );
            })() : null}

            {/* ── URL filter warning banner (shown during run when filter drops too much) ── */}
            {urlFilterWarning && (
              <div className={`rounded-lg border p-2.5 space-y-2 text-[11px] ${
                urlFilterWarning.kind === "category_pages" ? "bg-red-50 border-red-300" : "bg-amber-50 border-amber-300"
              }`}>
                <div className="flex items-center gap-1.5 font-semibold">
                  <AlertTriangle className={`w-3.5 h-3.5 shrink-0 ${urlFilterWarning.kind === "category_pages" ? "text-red-500" : "text-amber-500"}`} />
                  {urlFilterWarning.kind === "category_pages" ? (
                    <span className="text-red-800">Wrong pages — category pages only ({urlFilterWarning.categoryCount}/{urlFilterWarning.totalKept} URLs have no degree qualifier)</span>
                  ) : (
                    <span className="text-amber-800">URL filter excluded {urlFilterWarning.dropPct?.toFixed(0)}% of discovered links</span>
                  )}
                </div>
                {urlFilterWarning.kind === "category_pages" ? (
                  <p className="text-red-700 leading-relaxed">
                    The <code className="font-mono bg-red-100 px-0.5 rounded">allow_url_patterns</code> filter is keeping subject/category listing pages, not individual course pages. Staged count will be 0.
                  </p>
                ) : (
                  <>
                    <p className="text-amber-700 leading-relaxed">
                      {urlFilterWarning.ruleType === "block"
                        ? <><code className="font-mono bg-amber-100 px-0.5 rounded">block_url_patterns</code> removed {urlFilterWarning.dropped} URLs — only {urlFilterWarning.kept} remain for extraction.</>
                        : urlFilterWarning.ruleType === "must_contain"
                        ? <><code className="font-mono bg-amber-100 px-0.5 rounded">must_contain</code> removed {urlFilterWarning.dropped} URLs — only {urlFilterWarning.kept} remain for extraction.</>
                        : urlFilterWarning.ruleType === "course_detail"
                        ? <><code className="font-mono bg-amber-100 px-0.5 rounded">course_detail_url_patterns</code> removed {urlFilterWarning.dropped} URLs — only {urlFilterWarning.kept} remain for extraction.</>
                        : urlFilterWarning.ruleType === "unknown"
                        ? <>A URL filter removed {urlFilterWarning.dropped} discovered URLs before extraction; no URLs remained.</>
                        : <><code className="font-mono bg-amber-100 px-0.5 rounded">allow_url_patterns</code> matched {urlFilterWarning.kept} links and excluded {urlFilterWarning.dropped}. Excluded links may include navigation, forms, and archived pages; this count does not establish missing courses.</>
                      }
                    </p>
                    {urlFilterWarning.patternBreakdown && Object.keys(urlFilterWarning.patternBreakdown).length > 0 && (
                      <div className="space-y-1">
                        <p className="text-[10px] font-semibold text-amber-700 uppercase tracking-wide">Problem rule</p>
                        {Object.entries(urlFilterWarning.patternBreakdown).sort(([,a],[,b]) => b - a).map(([pat, count]) => (
                          <div key={pat} className="flex items-center gap-1.5 bg-white border border-amber-200 rounded px-1.5 py-1">
                            <code className="font-mono text-[9px] text-red-700 flex-1 min-w-0 truncate" title={pat}>{pat}</code>
                            <span className="text-[9px] font-bold text-red-600 shrink-0">{count} URLs</span>
                          </div>
                        ))}
                      </div>
                    )}
                    {urlFilterWarning.droppedSample && urlFilterWarning.droppedSample.length > 0 && (
                      <div className="space-y-0.5">
                        <p className="text-[10px] font-semibold text-amber-600 uppercase tracking-wide">Sample dropped</p>
                        <div className="bg-white border border-amber-200 rounded p-1.5 space-y-0.5 max-h-[80px] overflow-y-auto">
                          {urlFilterWarning.droppedSample.map((u, i) => (
                            <div key={i} className="font-mono text-[9px] text-gray-600 truncate" title={u}>{u.replace(/^https?:\/\/[^/]+/, "")}</div>
                          ))}
                        </div>
                      </div>
                    )}
                    <p className="text-[10px] font-semibold text-amber-800">
                      No technical editing is required. Use automatic repair below, then retry the scrape.
                    </p>
                  </>
                )}
              </div>
            )}

            {/* Compact log stream */}
            <div className="relative">
              <div
                ref={logContainerRef}
                className="flex-1 min-h-[160px] max-h-[420px] overflow-y-auto bg-gray-950 rounded-lg p-2 font-mono text-[10px] leading-relaxed"
                onScroll={(e) => {
                  // Ignore scroll events we triggered ourselves (programmatic scrollTop=).
                  if (skipNextScrollEventRef.current) {
                    skipNextScrollEventRef.current = false;
                    return;
                  }
                  const el = e.currentTarget;
                  userScrolledUpRef.current = el.scrollHeight - el.scrollTop - el.clientHeight > 40;
                }}
              >
                {logs.length === 0 ? (
                  jobStatus === "queued" ? (
                    <div className="flex flex-col gap-1.5 pt-2">
                      <span className="text-amber-400 font-medium">⏳ Queued — waiting for a worker to pick up this job</span>
                      <span className="text-gray-500">This job is in the queue and will start automatically once a worker slot is available.</span>
                    </div>
                  ) : (
                    <span className="text-gray-500">Starting…</span>
                  )
                ) : logs.map((l, i) => (
                  <div key={i} className={`${logColor(l.event, l.phase)} break-words`}>
                    {providerSafeLogMessage(l, providerFailure)}
                  </div>
                ))}
                <div ref={logEndRef} />
              </div>
              {logs.length > 0 && !providerFailure && (
                <button
                  onClick={handleCopyLogs}
                  title="Copy all logs"
                  className="absolute top-1.5 right-1.5 p-1 rounded text-gray-500 hover:text-white hover:bg-gray-700 transition-colors"
                >
                  {copiedLogs ? <Check className="w-3.5 h-3.5 text-green-400" /> : <Copy className="w-3.5 h-3.5" />}
                </button>
              )}
            </div>

            <div className="flex gap-2">
              {phase === "running" && (
                <Button
                  onClick={handleStop}
                  disabled={stopping}
                  variant="outline"
                  size="sm"
                  className="flex-1 border-red-300 text-red-700 hover:bg-red-50"
                >
                  {stopping ? <Loader2 className="w-3.5 h-3.5 animate-spin mr-1.5" /> : <StopCircle className="w-3.5 h-3.5 mr-1.5" />}
                  {stopping ? "Stopping…" : "Stop"}
                </Button>
              )}
              {phase === "error" && !providerFailure && (
                <>
                  <Button
                    onClick={() => void handleStart()}
                    disabled={!activeJobId || !scrapeUrl.trim()}
                    size="sm"
                    className="flex-1 bg-blue-600 hover:bg-blue-700"
                    title="Start a new run and skip course URLs already saved by the interrupted run"
                  >
                    <Play className="w-3.5 h-3.5 mr-1.5" />Continue
                  </Button>
                  <Button onClick={resetToIdle} variant="outline" size="sm" className="flex-1">
                    <RefreshCw className="w-3.5 h-3.5 mr-1.5" />New Scrape
                  </Button>
                </>
              )}
              {phase === "waiting" && (
                <>
                  <Button
                    onClick={() => void handleStart()}
                    disabled={!scrapeUrl.trim()}
                    size="sm"
                    className="flex-1 bg-amber-600 hover:bg-amber-700"
                  >
                    <RefreshCw className="w-3.5 h-3.5 mr-1.5" />Check and try again
                  </Button>
                  <Button onClick={resetToIdle} variant="outline" size="sm" className="flex-1">
                    Back
                  </Button>
                </>
              )}
            </div>
            {phase === "running" && activeJobId && (
              <LiveScrapeAssistant
                key={activeJobId}
                jobId={activeJobId}
                progress={progressLog?.total ? { current: progressLog.current ?? 0, total: progressLog.total } : undefined}
                onChanged={handleAssistantChanged}
                onReviewJob={id => onReviewReady(id, uniName, true)}
              />
            )}
            {(phase === "error" || phase === "waiting") && (repairJobId ?? activeJobId) && (
              <ScrapePromptAssistant
                key={repairJobId ?? activeJobId}
                jobId={(repairJobId ?? activeJobId)!}
                onChanged={handleAssistantChanged}
                onReviewJob={id => onReviewReady(id, uniName, true)}
              />
            )}
            {phase === "error" && providerFailure && repairJobId && (
              <div
                className="rounded-lg border border-violet-200 bg-violet-50 p-2.5 space-y-2"
                data-testid={`provider-discovery-repair-${repairJobId}`}
              >
                <div className="flex items-center gap-1.5">
                  <Bot className="w-3.5 h-3.5 text-violet-700" />
                  <span className="text-[11px] font-semibold text-violet-900">Course search unavailable</span>
                </div>
                <p className="text-[10px] leading-relaxed text-violet-800">
                  Course search is unavailable. Automatic repair can try official alternatives and retry discovery.
                </p>
                {can("scraping.trigger") ? (
                  <Button
                    type="button"
                    data-testid={`button-repair-discovery-${repairJobId}`}
                    onClick={() => {
                      const blocked = aiRepairSession?.autonomous?.phase === "blocked";
                      if (blocked) {
                        setCourseReportOpenRequest(value => value + 1);
                        requestAnimationFrame(() => {
                          document.getElementById(`course-report-${slotIndex}`)
                            ?.scrollIntoView?.({ behavior: "smooth", block: "start" });
                        });
                        return;
                      }
                      void handleAiRepair();
                    }}
                    disabled={aiRepairLoading || aiRepairPolling}
                    size="sm"
                    className="w-full bg-violet-600 hover:bg-violet-700"
                  >
                    {(aiRepairLoading || aiRepairPolling)
                      ? <Loader2 className="w-3.5 h-3.5 animate-spin mr-1.5" />
                      : <Radar className="w-3.5 h-3.5 mr-1.5" />}
                    {aiRepairSession?.autonomous?.phase === "blocked"
                      ? "Report official catalogue or course URL"
                      : aiRepairPolling
                        ? "Trying official alternatives…"
                        : aiRepairSession?.status === "failed"
                          ? "Repair discovery and retry again"
                          : "Repair discovery and retry"}
                  </Button>
                ) : (
                  <p className="text-[10px] text-violet-800" data-testid="text-repair-permission-required">
                    You do not have permission to start a discovery retry.
                  </p>
                )}
                {aiRepairSession?.autonomous && (
                  <AiRepairProgress
                    autonomous={aiRepairSession.autonomous}
                    liveProbe={aiRepairSession.live_probe}
                    currentAttempt={aiRepairSession.current_attempt}
                    maxAttempts={aiRepairSession.max_attempts}
                    audienceReviews={aiRepairSession.audience_reviews}
                    onOpenVerificationJob={jobId => onReviewReady(jobId, uniName, true)}
                    onReportOfficialCourse={openOfficialCourseReport}
                  />
                )}
              </div>
            )}
            {phase === "error" && !providerFailure && urlFilterWarning?.kind === "high_drop_rate" && repairJobId && (
              <div className="rounded-lg border border-violet-200 bg-violet-50 p-2.5 space-y-2">
                <div className="flex items-center gap-1.5">
                  <Bot className="w-3.5 h-3.5 text-violet-700" />
                  <span className="text-[11px] font-semibold text-violet-900">Automatic repair</span>
                </div>
                <p className="text-[10px] leading-relaxed text-violet-800">
                  Checks official pages and retries only changes it can verify. You do not need to edit scraper settings.
                </p>
                <Button
                  type="button"
                  onClick={() => void handleAiRepair()}
                  disabled={aiRepairLoading || aiRepairPolling}
                  size="sm"
                  className="w-full bg-violet-600 hover:bg-violet-700"
                >
                  {(aiRepairLoading || aiRepairPolling)
                    ? <Loader2 className="w-3.5 h-3.5 animate-spin mr-1.5" />
                    : <Bot className="w-3.5 h-3.5 mr-1.5" />
                  }
                  {aiRepairPolling
                    ? `Repairing… attempt ${aiRepairSession?.current_attempt ?? 0}/${aiRepairSession?.max_attempts ?? aiRepairSession?.autonomous?.limits?.max_attempts ?? 5}`
                    : aiRepairSession?.status === "failed"
                    ? "Try automatic repair again"
                    : "Run automatic repair"
                  }
                </Button>
                {aiRepairSession?.autonomous && (
                  <AiRepairProgress
                    autonomous={aiRepairSession.autonomous}
                    liveProbe={aiRepairSession.live_probe}
                    currentAttempt={aiRepairSession.current_attempt}
                    maxAttempts={aiRepairSession.max_attempts}
                    audienceReviews={aiRepairSession.audience_reviews}
                    onOpenVerificationJob={jobId => onReviewReady(jobId, uniName, true)}
                    onReportOfficialCourse={openOfficialCourseReport}
                  />
                )}
              </div>
            )}
            {phase === "error" && activeJobId && !providerFailure && (
              <p className="text-[11px] text-gray-500 text-center">
                Continue keeps saved courses and resumes the remaining URLs.
              </p>
            )}
          </>
        )}

        {/* ── DONE: Result summary ──────────────────────────────────── */}
        {replayPhase === "idle" && phase === "done" && (
          <>
            {/* URL filter warning persists into done state (suppress false-alarm category_pages when full discovery passed) */}
            {urlFilterWarning && !(urlFilterWarning.kind === "category_pages" && universitySummary?.fullDiscoveryPassed) && (
              <div className={`rounded-lg border p-2.5 space-y-2 text-[11px] ${
                urlFilterWarning.kind === "category_pages" ? "bg-red-50 border-red-300" : "bg-amber-50 border-amber-300"
              }`}>
                <div className="flex items-center gap-1.5 font-semibold">
                  <AlertTriangle className={`w-3.5 h-3.5 shrink-0 ${urlFilterWarning.kind === "category_pages" ? "text-red-500" : "text-amber-500"}`} />
                  {urlFilterWarning.kind === "category_pages" ? (
                    <span className="text-red-800">Discovery issue: category pages were selected instead of course pages</span>
                  ) : (
                    <span className="text-amber-800">URL filter excluded {urlFilterWarning.dropPct?.toFixed(0)}% of discovered links</span>
                  )}
                </div>
                {urlFilterWarning.kind === "category_pages" ? (
                  <p className="text-red-700 leading-relaxed">Fix the <code className="font-mono bg-red-100 px-0.5 rounded">allow_url_patterns</code> regex to match individual course detail pages, then re-run.</p>
                ) : (
                  <>
                    <p className="text-amber-700 leading-relaxed">
                      {urlFilterWarning.ruleType === "block"
                        ? <><code className="font-mono bg-amber-100 px-0.5 rounded">block_url_patterns</code> excluded {urlFilterWarning.dropped} links; {urlFilterWarning.kept} passed the URL filters.</>
                        : urlFilterWarning.ruleType === "must_contain"
                        ? <><code className="font-mono bg-amber-100 px-0.5 rounded">must_contain</code> excluded {urlFilterWarning.dropped} links; {urlFilterWarning.kept} passed the URL filters.</>
                        : urlFilterWarning.ruleType === "course_detail"
                        ? <><code className="font-mono bg-amber-100 px-0.5 rounded">course_detail_url_patterns</code> excluded {urlFilterWarning.dropped} links; {urlFilterWarning.kept} passed the URL filters.</>
                        : urlFilterWarning.ruleType === "unknown"
                        ? <>A URL filter removed {urlFilterWarning.dropped} discovered URLs before extraction; no courses were staged.</>
                        : <><code className="font-mono bg-amber-100 px-0.5 rounded">allow_url_patterns</code> matched {urlFilterWarning.kept} links and excluded {urlFilterWarning.dropped}. Excluded links may include navigation, forms, and archived pages; this count does not establish missing courses.</>
                      }
                    </p>
                    {urlFilterWarning.patternBreakdown && Object.keys(urlFilterWarning.patternBreakdown).length > 0 && (
                      <div className="space-y-1">
                        <p className="text-[10px] font-semibold text-amber-700 uppercase tracking-wide">Problem rule</p>
                        {Object.entries(urlFilterWarning.patternBreakdown).sort(([,a],[,b]) => b - a).map(([pat, count]) => (
                          <div key={pat} className="flex items-center gap-1.5 bg-white border border-amber-200 rounded px-1.5 py-1">
                            <code className="font-mono text-[9px] text-red-700 flex-1 min-w-0 truncate" title={pat}>{pat}</code>
                            <span className="text-[9px] font-bold text-red-600 shrink-0">{count} URLs dropped</span>
                          </div>
                        ))}
                      </div>
                    )}
                    {urlFilterWarning.droppedSample && urlFilterWarning.droppedSample.length > 0 && (
                      <div className="space-y-0.5">
                        <p className="text-[10px] font-semibold text-amber-600 uppercase tracking-wide">Sample dropped</p>
                        <div className="bg-white border border-amber-200 rounded p-1.5 space-y-0.5 max-h-[60px] overflow-y-auto">
                          {urlFilterWarning.droppedSample.map((u, i) => (
                            <div key={i} className="font-mono text-[9px] text-gray-600 truncate" title={u}>{u.replace(/^https?:\/\/[^/]+/, "")}</div>
                          ))}
                        </div>
                      </div>
                    )}
                    {/* ── OpenAI autonomous repair panel ── */}
                    {repairLoading && (
                      <div className="flex items-center gap-1.5 text-[10px] text-gray-500 pt-1">
                        <Loader2 className="w-3 h-3 animate-spin" />
                        Preparing URL evidence…
                      </div>
                    )}
                    {shouldShowAutomaticUrlRepair(repairJobId, urlFilterWarning.kind) && (
                        <div className="space-y-2 pt-1.5 border-t border-amber-200 mt-1.5">
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <span className="text-[9px] font-bold px-1.5 py-0.5 bg-violet-100 text-violet-700 rounded-full border border-violet-200 shrink-0">Automatic repair</span>
                            <span className="text-[10px] text-gray-600 leading-snug">
                              Tests official live sources, applies only a validated config, and automatically runs one verification scrape. Courses stay staged for review.
                            </span>
                          </div>
                          <button
                            type="button"
                            onClick={handleAiRepair}
                            disabled={aiRepairLoading || aiRepairPolling}
                            className="text-[10px] bg-violet-600 hover:bg-violet-700 text-white px-2.5 py-1.5 rounded flex items-center gap-1.5 disabled:opacity-50 font-semibold"
                          >
                            {(aiRepairLoading || aiRepairPolling)
                              ? <Loader2 className="w-3 h-3 animate-spin" />
                              : <Bot className="w-3 h-3" />
                            }
                            {aiRepairPolling
                              ? `Repairing… attempt ${aiRepairSession?.current_attempt ?? 0}/${aiRepairSession?.max_attempts ?? aiRepairSession?.autonomous?.limits?.max_attempts ?? 5}`
                              : aiRepairSession?.status === "completed"
                              ? "Run one-click repair again"
                              : aiRepairSession?.status === "failed"
                              ? "Try one-click AI repair again"
                              : "One-click AI repair"
                            }
                          </button>
                          {aiRepairSession?.autonomous && (
                            <AiRepairProgress
                              autonomous={aiRepairSession.autonomous}
                              liveProbe={aiRepairSession.live_probe}
                              currentAttempt={aiRepairSession.current_attempt}
                              maxAttempts={aiRepairSession.max_attempts}
                              audienceReviews={aiRepairSession.audience_reviews}
                              onOpenVerificationJob={jobId => onReviewReady(jobId, uniName, true)}
                              onReportOfficialCourse={openOfficialCourseReport}
                            />
                          )}
                          {!aiRepairSession?.autonomous && aiRepairSession?.status === "completed" && aiRepairSession.final_verdict && (() => {
                            const lastAttempt = aiRepairSession.attempts?.[aiRepairSession.attempts.length - 1];
                            const total = lastAttempt?.total_test_urls ?? 0;
                            const passing = lastAttempt?.after_pass_count ?? 0;
                            const filterValidated = total === 0 || passing >= Math.ceil(total * 0.5);
                            return (
                              <div className={`text-[10px] rounded px-2 py-1.5 border ${
                                filterValidated
                                  ? "text-amber-800 bg-amber-50 border-amber-200"
                                  : "text-red-800 bg-red-50 border-red-200"
                              }`}>
                                <strong>{filterValidated ? "Repair saved:" : "Repair not verified:"}</strong>{" "}
                                {filterValidated
                                  ? `${aiRepairSession.final_verdict} Retry the scrape to verify courses are imported.`
                                  : `Only ${passing}/${total} known course URLs pass. The issue is not fixed.`}
                              </div>
                            );
                          })()}
                          {!aiRepairSession?.autonomous && aiRepairSession?.status === "failed" && (
                            <div className="text-[10px] text-red-700 bg-red-50 border border-red-200 rounded px-2 py-1.5">
                              <strong>Automatic repair did not fix the scrape:</strong> {aiRepairSession.error || "The proposed repair did not pass validation."}
                            </div>
                          )}
                          {aiRepairSession?.attempts?.map((attempt) => (
                            <div key={attempt.attempt_number} className="text-[10px] text-gray-700 bg-white border border-amber-200 rounded px-2 py-1.5">
                              Attempt {attempt.attempt_number}: {attempt.diagnosis}
                              {attempt.total_test_urls > 0 && (
                                <span className="font-semibold text-green-700">
                                  {" "}· URLs passing {attempt.before_pass_count}/{attempt.total_test_urls} → {attempt.after_pass_count}/{attempt.total_test_urls}
                                </span>
                              )}
                            </div>
                          ))}
                        </div>
                    )}
                    {selectedUni && !isNaN(parseInt(selectedUni)) && (
                      <a href={`/universities/${selectedUni}/recipe`} className="inline-flex items-center gap-1 text-[10px] text-blue-600 hover:underline font-semibold">
                        Manual option: open Recipe Editor →
                      </a>
                    )}
                  </>
                )}
                {/* URL filter test tool */}
                {completedJobId && (
                  <details className={`rounded border p-2 space-y-1.5 ${urlFilterWarning.kind === "category_pages" ? "border-red-200 bg-red-25" : "border-amber-200 bg-white"}`} style={{background: "rgba(255,255,255,0.6)"}}>
                    <button
                      type="button"
                      onClick={() => setShowUrlTestPanel(v => !v)}
                      className="flex items-center gap-1 text-[10px] font-semibold text-gray-600 hover:text-gray-800"
                    >
                      <ChevronDown className={`w-2.5 h-2.5 transition-transform ${showUrlTestPanel ? "rotate-180" : ""}`} />
                      Advanced technical details
                    </button>
                    {showUrlTestPanel && (
                      <div className="space-y-1.5 pt-1">
                        <p className="text-[9px] text-gray-500 leading-relaxed">
                          Paste candidate URLs below (one per line). The test uses this university's current URL-filter config automatically.
                        </p>
                        <textarea
                          value={urlTestInput}
                          onChange={e => setUrlTestInput(e.target.value)}
                          placeholder={"https://www.jcu.edu.au/courses/bachelor-of-science\nhttps://www.jcu.edu.au/courses/linkassets/science"}
                          rows={3}
                          className="w-full text-[9px] font-mono rounded border border-gray-200 p-1.5 resize-none focus:outline-none focus:ring-1 focus:ring-blue-300"
                        />
                        <div className="flex items-center gap-2">
                          <button
                            type="button"
                            onClick={() => handleTestUrlFilter(completedJobId)}
                            disabled={urlTestLoading || !urlTestInput.trim()}
                            className="text-[10px] bg-blue-600 hover:bg-blue-700 text-white px-2 py-1 rounded flex items-center gap-1 disabled:opacity-50"
                          >
                            {urlTestLoading ? <Loader2 className="w-2.5 h-2.5 animate-spin" /> : <Eye className="w-2.5 h-2.5" />}
                            Simulate
                          </button>
                          {urlTestResults && (
                            <span className="text-[9px] text-gray-500">
                              {urlTestResults.summary.kept_count}/{urlTestResults.summary.total} pass
                              {urlTestResults.summary.dropped_count > 0 && (
                                <span className="text-red-600 ml-1">· {urlTestResults.summary.dropped_count} dropped ({urlTestResults.summary.drop_pct}%)</span>
                              )}
                            </span>
                          )}
                        </div>
                        {urlTestError && (
                          <div className="text-[9px] text-red-600 bg-red-50 rounded px-1.5 py-1">{urlTestError}</div>
                        )}
                        {urlTestResults && urlTestResults.results.length > 0 && (
                          <div className="space-y-0.5">
                            {urlTestResults.results.map((r, i) => (
                              <div key={i} className={`flex items-start gap-1.5 text-[9px] rounded px-1.5 py-1 ${r.passed ? "bg-green-50 border border-green-200" : "bg-red-50 border border-red-200"}`}>
                                <span className="shrink-0 font-bold">{r.passed ? "✅" : "❌"}</span>
                                <div className="min-w-0 flex-1">
                                  <div className="font-mono truncate text-gray-700" title={r.url}>{r.url}</div>
                                  {r.passed && r.matching_allow_pattern && (
                                    <div className="text-green-600 truncate">matched: <code className="bg-green-100 px-0.5 rounded">{r.matching_allow_pattern}</code></div>
                                  )}
                                  {!r.passed && r.drop_reason && (
                                    <div className="text-red-600 truncate">{r.drop_reason}</div>
                                  )}
                                </div>
                              </div>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                  </details>
                )}
              </div>
            )}

            {(universitySummary || resultSummary) && (
              <div className="space-y-1.5">
                {universitySummary ? (
                  <>
                    <div className="grid grid-cols-3 gap-2 text-center" data-testid="scrape-card-university-summary">
                      <div className="bg-green-50 rounded-lg p-2">
                        <div className="text-lg font-bold text-green-700">{universitySummary.pending}</div>
                        <div className="text-xs text-green-600">
                          Pending{universitySummary.tbcCount > 0 ? ` (${universitySummary.tbcCount} TBC)` : ""}
                        </div>
                      </div>
                      <div className="bg-amber-50 rounded-lg p-2">
                        <div className="text-lg font-bold text-amber-700">{universitySummary.held}</div>
                        <div className="text-xs text-amber-600">Held</div>
                      </div>
                      <div className="bg-slate-50 rounded-lg p-2">
                        <div className="text-lg font-bold text-slate-700">{universitySummary.excluded}</div>
                        <div className="text-xs text-slate-600">Excluded</div>
                      </div>
                    </div>
                    <div className="text-[11px] text-muted-foreground text-center space-y-0.5" data-testid="scrape-card-coverage">
                      <div>
                        Catalogue {universitySummary.catalogueTotal} · Found {universitySummary.found} · Eligible {universitySummary.eligible}
                        {universitySummary.approved > 0 ? ` · Approved ${universitySummary.approved}` : ""}
                      </div>
                      {Object.keys(universitySummary.excludedByReason).length > 0 && (
                        <div className="text-[10px] text-slate-500 truncate" title={Object.entries(universitySummary.excludedByReason).map(([k, v]) => `${k}: ${v}`).join(", ")}>
                          Excluded: {Object.entries(universitySummary.excludedByReason).slice(0, 4).map(([k, v]) => `${k.replace(/_/g, " ")} ${v}`).join(" · ")}
                        </div>
                      )}
                      {resultSummary && (
                        <div className="text-[10px] text-slate-400">
                          Last run: {resultSummary.imported} staged · {resultSummary.skipped} skipped · {resultSummary.errors} errors
                        </div>
                      )}
                    </div>
                  </>
                ) : resultSummary ? (
                  <>
                    <div className="grid grid-cols-3 gap-2 text-center">
                      <div className="bg-green-50 rounded-lg p-2">
                        <div className="text-lg font-bold text-green-700">{resultSummary.imported}</div>
                        <div className="text-xs text-green-600">Staged</div>
                      </div>
                      <div className="bg-amber-50 rounded-lg p-2">
                        <div className="text-lg font-bold text-amber-700">{resultSummary.skipped}</div>
                        <div className="text-xs text-amber-600">Skipped</div>
                      </div>
                      <div className="bg-red-50 rounded-lg p-2">
                        <div className="text-lg font-bold text-red-700">{resultSummary.errors}</div>
                        <div className="text-xs text-red-600">Errors</div>
                      </div>
                    </div>
                    {(() => {
                      const accounted = resultSummary.imported + resultSummary.skipped;
                      const officialTotal = Math.max(accounted, progress?.total || 0);
                      if (officialTotal <= 0) return null;
                      return (
                        <div className="text-xs text-muted-foreground text-center" data-testid="scrape-card-coverage">
                          coverage: {accounted} of {officialTotal} official courses accounted for
                        </div>
                      );
                    })()}
                  </>
                ) : null}
              </div>
            )}

            {completedWithExtractionErrors && resultSummary && (
              <div role="alert" className="rounded-lg border border-amber-300 bg-amber-50 p-3 space-y-2" data-testid="banner-completed-with-errors">
                <div className="flex items-start gap-2">
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-700" />
                  <div className="text-xs text-amber-900 min-w-0 flex-1">
                    <p className="font-semibold">Completed with extraction errors — quality is not all clear</p>
                    <p className="mt-0.5 text-amber-800">
                      {resultSummary.errors} candidate{resultSummary.errors === 1 ? "" : "s"} failed extraction.
                      Review the failed URLs below and staged course quality before treating this run as successful.
                    </p>
                    {autoRetryDiagnosis?.summary && (
                      <p className="mt-1 text-[11px] font-medium text-amber-900">
                        Auto-retry diagnosis: {autoRetryDiagnosis.summary}
                      </p>
                    )}
                  </div>
                </div>
                {failedUrls.length > 0 && (
                  <details className="rounded border border-amber-200 bg-white/80 px-2.5 py-1.5 text-[11px] text-amber-950" open={failedUrls.length <= 10}>
                    <summary className="cursor-pointer font-medium select-none">
                      Failed URLs ({failedUrls.length}) — click to inspect each URL and reason
                    </summary>
                    <ul className="mt-1.5 max-h-48 space-y-1 overflow-y-auto pr-1">
                      {failedUrls.map((item) => (
                        <li key={item.url} className="border-t border-amber-100 pt-1 first:border-t-0 first:pt-0">
                          <a href={item.url} target="_blank" rel="noopener noreferrer" className="block break-all font-mono text-[10.5px] text-amber-900 underline">
                            {item.url}
                          </a>
                          <span className="text-[10.5px] text-amber-800">
                            {item.reason}{item.detail ? ` — ${item.detail}` : ""}
                          </span>
                        </li>
                      ))}
                    </ul>
                  </details>
                )}
              </div>
            )}

            {completedJobId && resultSummary &&
              countSuspiciousSkipped(resultSummary.skipped, completedSkipReasons) >= 10 &&
              countSuspiciousSkipped(resultSummary.skipped, completedSkipReasons) >
                Math.max(10, resultSummary.imported * 2) && (
              <div className="rounded-lg border border-amber-300 bg-amber-50 p-3 space-y-2">
                <div className="flex items-start gap-2">
                  <AlertTriangle className="w-4 h-4 text-amber-700 mt-0.5 shrink-0" />
                  <div>
                    <p className="text-xs font-semibold text-amber-900">
                      Suspicious rejection storm detected
                    </p>
                    <p className="text-xs text-amber-800 mt-0.5">
                      Most discovered courses were skipped. Recover them without developer
                      access by running a fresh discovery with the latest validated safety rules.
                    </p>
                  </div>
                </div>
                <Button
                  type="button"
                  onClick={handleRecoverSkipped}
                  disabled={recoveringSkipped}
                  size="sm"
                  className="w-full h-8 bg-amber-700 hover:bg-amber-800 text-white"
                  title="Bypass the discovery cache and re-run this university using the latest scraper rules"
                >
                  {recoveringSkipped
                    ? <Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" />
                    : <RotateCcw className="w-3.5 h-3.5 mr-1.5" />}
                  {recoveringSkipped
                    ? "Starting recovery…"
                    : `Recover ${countSuspiciousSkipped(resultSummary.skipped, completedSkipReasons)} suspicious skips`}
                </Button>
              </div>
            )}

            {/* ── Pipeline Performance Savings ─────────────────────── */}
            {performanceSavings && (
              <div className="rounded-lg border border-blue-100 bg-blue-50 p-3">
                <div className="text-xs font-semibold text-blue-800 mb-2">⚡ Performance Optimisations</div>
                <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-xs text-blue-700">
                  {performanceSavings.http_fetches_skipped > 0 && (
                    <div className="flex justify-between">
                      <span>HTTP fetches skipped</span>
                      <span className="font-medium">{performanceSavings.http_fetches_skipped}</span>
                    </div>
                  )}
                  {performanceSavings.empty_text_ai_skipped > 0 && (
                    <div className="flex justify-between">
                      <span>Empty-text AI skipped</span>
                      <span className="font-medium">{performanceSavings.empty_text_ai_skipped}</span>
                    </div>
                  )}
                  {(performanceSavings.browser_retry_empty_text ?? 0) > 0 && (
                    <div className="flex justify-between">
                      <span>Browser retry (still empty)</span>
                      <span className="font-medium">{performanceSavings.browser_retry_empty_text}</span>
                    </div>
                  )}
                  {(performanceSavings.skipped_empty_text ?? 0) > 0 && (
                    <div className="flex justify-between">
                      <span>Courses skipped (no text)</span>
                      <span className="font-medium text-orange-600">{performanceSavings.skipped_empty_text}</span>
                    </div>
                  )}
                  {(performanceSavings.fallback_skipped_empty_text ?? 0) > 0 && (
                    <div className="flex justify-between">
                      <span>Defaults suppressed (no text)</span>
                      <span className="font-medium">{performanceSavings.fallback_skipped_empty_text}</span>
                    </div>
                  )}
                  {(performanceSavings.cpd_skipped ?? 0) > 0 && (
                    <div className="flex justify-between">
                      <span>CPD / short-course filtered</span>
                      <span className="font-medium text-amber-600">{performanceSavings.cpd_skipped}</span>
                    </div>
                  )}
                  {performanceSavings.vision_ocr_skipped > 0 && (
                    <div className="flex justify-between">
                      <span>Vision OCR skipped</span>
                      <span className="font-medium">{performanceSavings.vision_ocr_skipped}</span>
                    </div>
                  )}
                  {performanceSavings.estimated_seconds_saved > 0 && (
                    <div className="flex justify-between">
                      <span>Est. runtime saved</span>
                      <span className="font-medium">
                        {performanceSavings.estimated_seconds_saved >= 60
                          ? `${Math.round(performanceSavings.estimated_seconds_saved / 60)} min`
                          : `${performanceSavings.estimated_seconds_saved} s`}
                      </span>
                    </div>
                  )}
                  {performanceSavings.estimated_ai_calls_saved > 0 && (
                    <div className="flex justify-between">
                      <span>Est. AI calls saved</span>
                      <span className="font-medium">{performanceSavings.estimated_ai_calls_saved}</span>
                    </div>
                  )}
                  {performanceSavings.estimated_cost_saved_usd > 0 && (
                    <div className="flex justify-between col-span-2 border-t border-blue-200 pt-1 mt-0.5">
                      <span>Est. AI cost saved</span>
                      <span className="font-medium text-blue-900">${performanceSavings.estimated_cost_saved_usd.toFixed(4)}</span>
                    </div>
                  )}
                </div>
              </div>
            )}

            {/* ── Auto API Discovery ───────────────────────────────── */}
            {selectedUni && selectedUni !== ALL && !isNaN(parseInt(selectedUni)) && (
              (((performanceSavings?.skipped_empty_text ?? 0) > 30) || apiDiscStatus !== "idle") && (
              <div className="rounded-lg border border-purple-100 bg-purple-50 p-3">
                <div className="flex items-center justify-between mb-2">
                  <div className="text-xs font-semibold text-purple-800 flex items-center gap-1.5">
                    <Radar className="w-3.5 h-3.5" />
                    Auto API Discovery
                  </div>
                  <div className="flex items-center gap-1.5">
                    {apiDiscStatus === "idle" && (
                      <Button
                        size="sm"
                        variant="outline"
                        className="h-6 text-xs border-purple-300 text-purple-700 hover:bg-purple-100 px-2"
                        onClick={handleDiscoverApi}
                      >
                        Find API automatically
                      </Button>
                    )}
                    {apiDiscStatus !== "idle" && (
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-5 text-[10px] text-purple-400 hover:text-purple-600 px-1"
                        onClick={() => {
                          setApiDiscStatus("idle");
                          setApiDiscResult(null);
                          setApiDiscError(null);
                          setApiDiscJobId(null);
                          setApiDiscCopied(null);
                        }}
                      >
                        Reset
                      </Button>
                    )}
                  </div>
                </div>

                {/* Context hint when idle */}
                {apiDiscStatus === "idle" && (performanceSavings?.skipped_empty_text ?? 0) > 30 && (
                  <p className="text-xs text-purple-600 mb-2">
                    <span className="font-medium text-orange-600">{performanceSavings?.skipped_empty_text}</span> course pages
                    returned no text — the site likely serves data via a hidden JSON API.
                    Click <span className="font-medium">Find API automatically</span> to open sample pages
                    in Playwright, intercept network requests, and identify the endpoint.
                  </p>
                )}

                {/* Loading state */}
                {apiDiscStatus === "running" && (
                  <div className="space-y-1.5">
                    <div className="flex items-center gap-2 text-xs text-purple-600">
                      <Loader2 className="w-3.5 h-3.5 animate-spin shrink-0" />
                      <span>Opening sample pages in Playwright and recording network traffic…</span>
                    </div>
                    <div className="text-[10px] text-purple-400 pl-5">
                      Step 1: Capture XHR/fetch JSON responses on 3 course URLs
                      <br />Step 2: Score candidates (content type · course fields · repeating endpoints)
                      <br />Step 3: Rank and generate YAML config snippets
                    </div>
                  </div>
                )}

                {/* Error */}
                {apiDiscError && (
                  <p className="text-xs text-red-600 mt-1">{apiDiscError}</p>
                )}

                {/* No candidates found */}
                {apiDiscResult?.status === "done" && apiDiscResult.candidates.length === 0 && (
                  <p className="text-xs text-purple-500 mt-1">
                    No JSON API endpoints detected on {apiDiscResult.sample_urls.length} sample page(s).
                    The site may use server-side rendering, Cloudflare-blocked responses, or a non-standard
                    data format. Try checking DevTools Network tab on a real course page for XHR calls.
                  </p>
                )}

                {/* Candidate cards */}
                {apiDiscResult?.candidates.map((c, i) => (
                  <div
                    key={i}
                    className={`mt-2 rounded border p-2.5 text-xs ${
                      i === 0
                        ? "border-purple-300 bg-white shadow-sm"
                        : "border-purple-100 bg-white/60"
                    }`}
                  >
                    {/* Header row */}
                    <div className="flex items-start gap-2 justify-between">
                      <span className="font-mono text-[10px] text-purple-900 break-all leading-tight">
                        {c.url}
                      </span>
                      <Badge
                        className={`shrink-0 text-[10px] px-1.5 py-0 ${
                          c.confidence === "high"
                            ? "bg-green-100 text-green-700 border-green-200"
                            : c.confidence === "medium"
                            ? "bg-yellow-100 text-yellow-700 border-yellow-200"
                            : "bg-gray-100 text-gray-500 border-gray-200"
                        }`}
                      >
                        {c.confidence} · {c.score}pts
                      </Badge>
                    </div>

                    {/* Stats */}
                    <div className="mt-1.5 text-purple-600 space-y-0.5">
                      <div>
                        <span className="font-medium">{c.method}</span>
                        {" · "}
                        {(c.size_bytes / 1024).toFixed(1)} KB
                        {" · "}
                        Found on{" "}
                        <span className="font-medium">{c.page_count}</span>/{apiDiscResult.sample_urls.length} sample pages
                        {c.is_paginated && (
                          <span className="ml-1 text-green-600 font-medium">· paginated</span>
                        )}
                      </div>
                      {c.fields_found.length > 0 && (
                        <div>
                          Fields detected:{" "}
                          <span className="font-medium text-purple-800">
                            {c.fields_found.join(", ")}
                          </span>
                        </div>
                      )}
                      {c.sample_keys.length > 0 && (
                        <div className="font-mono text-[10px] text-purple-400 leading-relaxed">
                          JSON keys: {c.sample_keys.slice(0, 10).join(", ")}
                        </div>
                      )}
                    </div>

                    {/* ── Apply API Config ── */}
                    {(() => {
                      const as = applyStates[i] ?? { status: "idle" };
                      return (
                        <div className="mt-3 space-y-2">
                          {/* Primary action row */}
                          <div className="flex items-center gap-2 flex-wrap">
                            {as.status === "applied" ? (
                              <div className="flex items-center gap-1 text-[10px] text-green-700 font-medium bg-green-50 border border-green-200 rounded px-2 py-1">
                                <Check className="w-3 h-3" />
                                Saved to <span className="font-mono">{as.slug}.yaml</span>
                              </div>
                            ) : (
                              <Button
                                size="sm"
                                disabled={as.status === "applying"}
                                className="h-6 text-[10px] px-2.5 bg-purple-700 hover:bg-purple-800 text-white"
                                onClick={() => handleApplyApiConfig(i)}
                              >
                                {as.status === "applying" ? (
                                  <><span className="animate-spin mr-1">⟳</span> Saving…</>
                                ) : (
                                  "Use this API →"
                                )}
                              </Button>
                            )}

                            <Button
                              size="sm"
                              variant="outline"
                              disabled={as.status === "smoke-running"}
                              className="h-6 text-[10px] px-2 border-purple-200 text-purple-700 hover:bg-purple-50"
                              onClick={() => handleSmokeTest(i)}
                            >
                              {as.status === "smoke-running" ? (
                                <><span className="animate-spin mr-1">⟳</span> Testing…</>
                              ) : (
                                "Run smoke test"
                              )}
                            </Button>

                            <Button
                              size="sm"
                              variant="outline"
                              className="h-6 text-[10px] px-2 border-purple-100 text-purple-500 hover:bg-purple-50"
                              onClick={() => {
                                navigator.clipboard.writeText(c.suggested_yaml);
                                setApiDiscCopied(i);
                                setTimeout(() => setApiDiscCopied(null), 2000);
                              }}
                            >
                              {apiDiscCopied === i ? (
                                <><Check className="w-2.5 h-2.5 mr-1 text-green-600" />Copied</>
                              ) : (
                                <><Copy className="w-2.5 h-2.5 mr-1" />Copy YAML</>
                              )}
                            </Button>
                          </div>

                          {/* Apply error */}
                          {as.status === "error" && as.error && (
                            <div className="text-[10px] text-red-600 bg-red-50 border border-red-200 rounded px-2 py-1">
                              ✗ {as.error}
                            </div>
                          )}

                          {/* Smoke test results */}
                          {(as.status === "smoke-done" || as.status === "smoke-error") && as.smokeResult && (
                            <div className={`rounded p-2 text-[10px] border ${as.smokeResult.ok ? "bg-green-50 border-green-200" : "bg-red-50 border-red-200"}`}>
                              <div className={`font-semibold mb-1 ${as.smokeResult.ok ? "text-green-700" : "text-red-700"}`}>
                                {as.smokeResult.ok
                                  ? `✓ API working — ${as.smokeResult.courses_found} course${as.smokeResult.courses_found !== 1 ? "s" : ""} found`
                                  : `✗ API failed — ${as.smokeResult.error}`}
                              </div>
                              {as.smokeResult.ok && as.smokeResult.sample_titles.length > 0 && (
                                <div className="mb-1">
                                  <span className="text-green-600 font-medium">Sample titles:</span>{" "}
                                  {as.smokeResult.sample_titles.map((t, ti) => (
                                    <span key={ti} className="text-green-800">
                                      {ti > 0 && <span className="text-green-400 mx-1">·</span>}
                                      {t}
                                    </span>
                                  ))}
                                </div>
                              )}
                              {as.smokeResult.ok && as.smokeResult.fields_detected.length > 0 && (
                                <div>
                                  <span className="text-green-600 font-medium">Fields:</span>{" "}
                                  <span className="text-green-800">{as.smokeResult.fields_detected.join(", ")}</span>
                                </div>
                              )}
                            </div>
                          )}

                          {/* Collapsible YAML */}
                          <details className="group">
                            <summary className="text-[10px] text-purple-400 cursor-pointer hover:text-purple-700 list-none flex items-center gap-1">
                              <span className="group-open:rotate-90 inline-block transition-transform">▶</span> View suggested YAML
                            </summary>
                            <pre className="mt-1 text-[10px] font-mono bg-purple-950 text-purple-100 rounded p-2 overflow-x-auto leading-relaxed whitespace-pre">
                              {c.suggested_yaml}
                            </pre>
                          </details>
                        </div>
                      );
                    })()}
                  </div>
                ))}

                {/* Sample URLs used */}
                {apiDiscResult && apiDiscResult.sample_urls.length > 0 && (
                  <div className="mt-2 text-[10px] text-purple-400">
                    Probed: {apiDiscResult.sample_urls.map((u, i) => (
                      <a key={i} href={u} target="_blank" rel="noopener noreferrer"
                        className="underline hover:text-purple-600 mr-2">
                        page {i + 1}
                      </a>
                    ))}
                  </div>
                )}
              </div>
            ))}

            {/* ── Category Landing Rejection Diagnostics ──────────── */}
            {categoryDiagnostics && (() => {
              const { skipReasons, skipReasonSamples } = categoryDiagnostics;
              const CATEGORY_TOTAL =
                (skipReasons["category_landing_page_missing_degree_qualifier"] ?? 0) +
                (skipReasons["category_landing_page_url_block"] ?? 0) +
                (skipReasons["category_landing_page_title_block"] ?? 0) +
                (skipReasons["category_landing_page_url_suffix"] ?? 0);
              if (CATEGORY_TOTAL === 0) return null;

              const SUB_REASONS: Array<{
                key: string;
                title: string;
                explanation: string;
                yamlFix?: string;
                infoOnly?: boolean;
              }> = [
                {
                  key: "category_landing_page_missing_degree_qualifier",
                  title: "Missing Degree Qualifier",
                  explanation:
                    "These may be real course pages where the H1 does not start with Bachelor, Master, MSc, MBA, PhD, Diploma, etc. " +
                    "If the URLs are already tightly limited to course pages, add skip_degree_qualifier_check: true in YAML.",
                  yamlFix: "extraction:\n  staging:\n    skip_degree_qualifier_check: true",
                },
                {
                  key: "category_landing_page_url_block",
                  title: "URL Blocklist Matched",
                  explanation:
                    "The global URL blocklist rejected these pages. If these are real course URLs for this university, " +
                    "narrow the block rule or add a host/YAML override.",
                },
                {
                  key: "category_landing_page_title_block",
                  title: "Title Blocklist Matched",
                  explanation:
                    "The page title matched a generic title block (e.g. 'Courses', 'Browse programmes'). " +
                    "If these are real course pages, check h1_selectors or course_name extraction.",
                },
                {
                  key: "category_landing_page_url_suffix",
                  title: "Category URL Suffix",
                  explanation:
                    "These URLs end with a suffix pattern that indicates a subject/specialisation picker page (e.g. /courses, /programmes). " +
                    "They are usually correct to reject — individual course URLs should be deeper in the path.",
                  infoOnly: true,
                },
              ];

              const activeReasons = SUB_REASONS.filter(r => (skipReasons[r.key] ?? 0) > 0);
              if (activeReasons.length === 0) return null;

              return (
                <div className="border border-orange-200 rounded-lg overflow-hidden">
                  <div className="px-3 py-2 bg-orange-50 border-b border-orange-200 flex items-center gap-1.5">
                    <AlertTriangle className="w-3.5 h-3.5 text-orange-600 shrink-0" />
                    <span className="text-xs font-semibold text-orange-800">Category Rejection Diagnostics</span>
                    <span className="ml-auto text-[10px] font-bold text-orange-700 bg-orange-100 border border-orange-200 px-1.5 py-0.5 rounded-full">
                      {CATEGORY_TOTAL} pages
                    </span>
                  </div>
                  <div className="p-3 space-y-3">
                    {CATEGORY_TOTAL >= 10 && (
                      <div className="text-[11px] bg-orange-50 border border-orange-200 rounded px-2.5 py-1.5 text-orange-800 leading-relaxed">
                        ⚠ Many pages rejected as category landing pages. Exact reason breakdown below.
                      </div>
                    )}
                    {activeReasons.map(({ key, title, explanation, yamlFix, infoOnly }) => {
                      const count = skipReasons[key] ?? 0;
                      const samples = skipReasonSamples[key] ?? [];
                      const severity = count >= 10 ? "high" : count >= 3 ? "medium" : "low";
                      return (
                        <div key={key} className={`rounded border-l-2 pl-2.5 pr-2 py-2 space-y-1.5 ${
                          severity === "high"   ? "border-red-400 bg-red-50" :
                          severity === "medium" ? "border-amber-400 bg-amber-50" :
                                                  "border-gray-300 bg-gray-50"
                        }`}>
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <span className={`text-[11px] font-semibold ${
                              severity === "high" ? "text-red-800" : severity === "medium" ? "text-amber-800" : "text-gray-700"
                            }`}>{title}</span>
                            <span className={`text-[9px] font-bold px-1.5 py-0.5 rounded-full ${
                              severity === "high"   ? "bg-red-200 text-red-700" :
                              severity === "medium" ? "bg-amber-200 text-amber-700" :
                                                      "bg-gray-200 text-gray-600"
                            }`}>{count} pages · {severity}</span>
                            {infoOnly && (
                              <span className="text-[9px] bg-blue-100 text-blue-600 px-1 py-0.5 rounded">informational</span>
                            )}
                          </div>
                          <p className="text-[10px] leading-relaxed text-gray-700">{explanation}</p>
                          {yamlFix && (
                            <div>
                              <p className="text-[9px] font-semibold text-gray-500 uppercase tracking-wide mb-0.5">YAML Fix</p>
                              <pre className="text-[9px] font-mono bg-gray-900 text-green-300 rounded p-1.5 overflow-x-auto whitespace-pre leading-relaxed">{yamlFix}</pre>
                            </div>
                          )}
                          {samples.length > 0 && (
                            <div>
                              <p className="text-[9px] font-semibold text-gray-500 uppercase tracking-wide mb-0.5">
                                Sample rejected pages ({samples.length})
                              </p>
                              <div className="space-y-1 max-h-[130px] overflow-y-auto bg-white border border-gray-200 rounded p-1.5">
                                {samples.map((s, i) => (
                                  <div key={i} className="text-[9px]">
                                    {s.name && (
                                      <div className="font-medium text-gray-700 truncate" title={s.name}>{s.name}</div>
                                    )}
                                    <div className="font-mono text-gray-500 truncate" title={s.url}>
                                      {s.url.replace(/^https?:\/\/[^/]+/, "") || s.url}
                                    </div>
                                  </div>
                                ))}
                              </div>
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </div>
              );
            })()}

            {/* ── Snapshot status badge ────────────────────────────── */}
            {completedJobId && (
              <div className="flex items-center gap-2 px-3 py-2 bg-gray-50 border border-gray-200 rounded-lg text-xs flex-wrap">
                <span className="font-semibold text-gray-600 shrink-0">Snapshots</span>
                <span className="text-gray-300">·</span>
                {snapshotSummaryLoading ? (
                  <Loader2 className="w-3 h-3 animate-spin text-gray-400" />
                ) : snapshotSummary ? (
                  <>
                    <span className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded font-medium ${
                      snapshotSummary.has_snapshots
                        ? "bg-emerald-100 text-emerald-700"
                        : "bg-gray-100 text-gray-500"
                    }`}>
                      {snapshotSummary.has_snapshots ? "✓ Available" : "None"}
                    </span>
                    <span className="text-gray-300">·</span>
                    <span className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded font-medium ${
                      snapshotSummary.replay_available
                        ? "bg-blue-100 text-blue-700"
                        : "bg-gray-100 text-gray-500"
                    }`}>
                      Replay: {snapshotSummary.replay_available ? "Ready" : "N/A"}
                    </span>
                    {snapshotSummary.snapshot_count > 0 && (
                      <>
                        <span className="text-gray-300">·</span>
                        <span className="text-gray-500">
                          {snapshotSummary.snapshot_count} snapshot{snapshotSummary.snapshot_count !== 1 ? "s" : ""}
                        </span>
                      </>
                    )}
                    {snapshotSummary.latest_snapshot_at && (
                      <>
                        <span className="text-gray-300">·</span>
                        <span className="text-gray-400">
                          Latest: {new Date(snapshotSummary.latest_snapshot_at).toISOString().replace("T", " ").slice(0, 16)} UTC
                        </span>
                      </>
                    )}
                  </>
                ) : (
                  <span className="text-gray-400 italic">unavailable</span>
                )}
              </div>
            )}

            {/* Review panel hosts the assistant when this job's review is open. */}
            {completedJobId && currentReview?.jobId !== completedJobId && (
              <ScrapePromptAssistant
                jobId={completedJobId}
                onChanged={handleAssistantChanged}
                onReviewJob={id => onReviewReady(id, uniName, true)}
              />
            )}

            {/* ── Quality Optimizer panel ─────────────────────────── */}
            {completedJobId && (
              <div className="border border-violet-200 rounded-lg overflow-hidden">
                <button
                  type="button"
                  className="w-full flex items-center justify-between px-3 py-2 bg-violet-50 hover:bg-violet-100 transition-colors"
                  onClick={() => setShowQualityPanel((v) => !v)}
                >
                  <div className="flex items-center gap-1.5">
                    <Zap className="w-3.5 h-3.5 text-violet-600" />
                    <span className="text-xs font-semibold text-violet-800">Quality Optimizer</span>
                    {qualityLoading && <Loader2 className="w-3 h-3 animate-spin text-violet-400" />}
                    {qualityData?.performance.pushed_above_threshold && qualityStatus === "idle" && (
                      <span className="text-[10px] bg-green-100 text-green-700 px-1.5 py-0.5 rounded-full font-medium">
                        ↑ Pushed to 85%+
                      </span>
                    )}
                    {qualityStatus === "queued" && (
                      <span className="text-[10px] bg-amber-100 text-amber-700 px-1.5 py-0.5 rounded-full font-medium flex items-center gap-1">
                        <Loader2 className="w-2.5 h-2.5 animate-spin" /> Queuing…
                      </span>
                    )}
                    {qualityStatus === "polling" && (
                      <span className="text-[10px] bg-blue-100 text-blue-700 px-1.5 py-0.5 rounded-full font-medium flex items-center gap-1">
                        <Loader2 className="w-2.5 h-2.5 animate-spin" /> Running…
                      </span>
                    )}
                    {qualityStatus === "done" && !qualityError && (
                      <span className="text-[10px] bg-green-100 text-green-700 px-1.5 py-0.5 rounded-full font-medium">
                        ✓ Complete
                      </span>
                    )}
                  </div>
                  <ChevronDown className={`w-3 h-3 text-violet-400 transition-transform ${showQualityPanel ? "rotate-180" : ""}`} />
                </button>

                {showQualityPanel && (
                  <div className="p-3 space-y-2.5">
                    {qualityError && (
                      <div className="text-[10px] text-red-500 bg-red-50 rounded px-2 py-1">{qualityError}</div>
                    )}

                    {qualityData && !qualityLoading && (
                      <>
                        {/* Completeness bar */}
                        <div className="flex items-center gap-3 text-[11px] flex-wrap">
                          <div>
                            <span className="text-gray-500">Completeness:</span>
                            <span className={`font-mono font-semibold ml-1 ${qualityData.current_avg_completeness >= 0.85 ? "text-green-700" : "text-amber-700"}`}>
                              {(qualityData.current_avg_completeness * 100).toFixed(1)}%
                            </span>
                          </div>
                          {qualityData.last_run && qualityData.last_run.overall_before !== qualityData.last_run.overall_after && (
                            <>
                              <span className="text-gray-300">·</span>
                              <div className="flex items-center gap-1">
                                <span className="text-gray-400 font-mono">{(qualityData.last_run.overall_before * 100).toFixed(1)}%</span>
                                <span className="text-gray-300">→</span>
                                <span className={`font-mono font-semibold ${qualityData.last_run.overall_after >= 0.85 ? "text-green-700" : "text-amber-700"}`}>
                                  {(qualityData.last_run.overall_after * 100).toFixed(1)}%
                                </span>
                                {qualityData.performance.completeness_gain_pct > 0 && (
                                  <span className="text-green-600 text-[10px] font-medium">+{qualityData.performance.completeness_gain_pct}%</span>
                                )}
                              </div>
                            </>
                          )}
                          {qualityData.last_run && qualityData.last_run.inline_improved > 0 && (
                            <span className="text-green-600 text-[10px]">
                              {qualityData.last_run.inline_improved} courses improved inline
                            </span>
                          )}
                        </div>

                        {/* Action list */}
                        {qualityData.last_run?.actions && qualityData.last_run.actions.length > 0 ? (
                          <div className="space-y-1">
                            {qualityData.last_run.actions.map((action, i) => (
                              <div key={i} className="flex items-start gap-2 text-[10px] px-2 py-1.5 rounded bg-gray-50 border border-gray-100">
                                <div className={`shrink-0 mt-1 w-1.5 h-1.5 rounded-full ${
                                  action.executed ? "bg-green-500" : action.skipped_reason ? "bg-gray-300" : "bg-red-400"
                                }`} />
                                <div className="flex-1 min-w-0 space-y-0.5">
                                  <div className="flex items-center gap-1.5 flex-wrap">
                                    <span className="font-semibold text-gray-700">
                                      {ACTION_LABELS[action.action_type] ?? action.action_type}
                                    </span>
                                    <span className="text-gray-400">→</span>
                                    <span className="text-violet-600 truncate max-w-[140px]">
                                      {action.target_fields.join(", ")}
                                    </span>
                                    {action.courses_improved > 0 && (
                                      <span className="bg-green-100 text-green-700 px-1 py-0.5 rounded font-medium shrink-0">
                                        +{action.courses_improved} courses
                                      </span>
                                    )}
                                    <span className={`px-1 py-0.5 rounded shrink-0 ${
                                      action.executed
                                        ? "bg-green-100 text-green-700"
                                        : action.skipped_reason
                                        ? "bg-gray-100 text-gray-500"
                                        : "bg-red-50 text-red-600"
                                    }`}>
                                      {action.executed ? "✓ done" : action.skipped_reason ? "↷ skipped" : "✗ failed"}
                                    </span>
                                  </div>
                                  <div className="text-gray-400 truncate">
                                    {action.skipped_reason || action.reason}
                                  </div>
                                  {action.result && !action.skipped_reason && (
                                    <div className="text-gray-500 truncate">{action.result}</div>
                                  )}
                                </div>
                              </div>
                            ))}
                          </div>
                        ) : (
                          <div className="text-[10px] text-gray-400 italic">
                            {qualityData.last_run
                              ? "No actions taken — all fields already meet quality thresholds."
                              : qualityData.current_avg_completeness >= 0.85
                              ? "Completeness already ≥85% — optimizer not required. You can still run it manually."
                              : qualityStatus === "polling"
                              ? "Optimizer running — results will appear here when complete."
                              : "No quality actions recorded yet. Run the optimizer below."}
                          </div>
                        )}

                        {/* Celery tasks dispatched */}
                        {qualityData.last_run?.celery_dispatched && qualityData.last_run.celery_dispatched.length > 0 && (
                          <div className="flex items-center gap-1.5 flex-wrap text-[10px] text-gray-500">
                            <span>Background tasks queued:</span>
                            {qualityData.last_run.celery_dispatched.map((t) => (
                              <span key={t} className="bg-violet-100 text-violet-700 px-1.5 py-0.5 rounded">
                                {ACTION_LABELS[t] ?? t}
                              </span>
                            ))}
                          </div>
                        )}

                        {/* Performance stats */}
                        {(qualityData.performance.jobs_in_gap > 0 || qualityData.performance.jobs_above_threshold > 0) && (
                          <div className="flex items-center gap-1 text-[10px] text-gray-400 border-t border-gray-100 pt-2">
                            <TrendingUp className="w-3 h-3 text-violet-400 shrink-0" />
                            <span>
                              {qualityData.performance.jobs_above_threshold} scrape run{qualityData.performance.jobs_above_threshold !== 1 ? "s" : ""} crossed 85%
                              {qualityData.performance.jobs_in_gap > 0 && ` · ${qualityData.performance.jobs_in_gap} in the 70–84% gap`}
                            </span>
                          </div>
                        )}
                      </>
                    )}

                    {/* Actions row */}
                    <div className="flex items-center gap-2 pt-1 border-t border-gray-100 flex-wrap">
                      <Button
                        onClick={handleRunOptimizer}
                        disabled={qualityStatus === "queued" || qualityStatus === "polling" || qualityLoading}
                        size="sm"
                        variant="outline"
                        className={`h-7 text-xs ${
                          qualityData && qualityData.current_avg_completeness >= 0.85
                            ? "border-gray-300 text-gray-500 hover:bg-gray-50"
                            : "border-violet-300 text-violet-700 hover:bg-violet-50"
                        }`}
                        title={qualityData && qualityData.current_avg_completeness >= 0.85
                          ? "Completeness already ≥85% — optimizer not required, but you can still run it manually"
                          : undefined}
                      >
                        {qualityStatus === "queued"
                          ? <><Loader2 className="w-3 h-3 animate-spin mr-1" />Queuing…</>
                          : qualityStatus === "polling"
                          ? <><Loader2 className="w-3 h-3 animate-spin mr-1" />Running…</>
                          : qualityData && qualityData.current_avg_completeness >= 0.85
                          ? <><Zap className="w-3 h-3 mr-1" />Run Anyway</>
                          : <><Zap className="w-3 h-3 mr-1" />Run Quality Optimizer</>}
                      </Button>
                      {qualityData && qualityData.current_avg_completeness >= 0.85 && qualityStatus === "idle" && (
                        <span className="text-[10px] text-gray-400 italic">
                          Optimizer not required — completeness already ≥85%
                        </span>
                      )}
                      <button
                        type="button"
                        onClick={() => completedJobId && fetchQualityData(completedJobId)}
                        disabled={qualityLoading}
                        className="text-[10px] text-gray-400 hover:text-gray-600 disabled:opacity-50 ml-auto"
                      >
                        ↻ Refresh
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}

            {/* ── AI Diagnostic Panel ─────────────────────────────────── */}
            {shouldShowScrapeDiagnostics(completedJobId, phase) && (
              <div className="border border-blue-200 rounded-lg overflow-hidden">
                <button
                  type="button"
                  className="w-full flex items-center justify-between px-3 py-2 bg-blue-50 hover:bg-blue-100 transition-colors"
                  onClick={() => {
                    if (!diagnoseResult && !diagnoseLoading) {
                      fetchDiagnose(completedJobId!);
                    } else {
                      setShowDiagnosePanel((v) => !v);
                    }
                  }}
                >
                  <div className="flex items-center gap-1.5">
                    <Bot className="w-3.5 h-3.5 text-blue-600" />
                    <span className="text-xs font-semibold text-blue-800">AI Scrape Diagnostics</span>
                    {diagnoseLoading && <Loader2 className="w-3 h-3 animate-spin text-blue-400" />}
                    {diagnoseResult?.ok && !diagnoseLoading && (
                      <span className="text-[10px] bg-blue-100 text-blue-700 px-1.5 py-0.5 rounded-full font-medium">
                        Analysed
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1">
                    {!diagnoseResult && !diagnoseLoading && (
                      <span className="text-[10px] text-blue-500 italic">Click to diagnose</span>
                    )}
                    <ChevronDown className={`w-3 h-3 text-blue-400 transition-transform ${showDiagnosePanel && diagnoseResult ? "rotate-180" : ""}`} />
                  </div>
                </button>

                {showDiagnosePanel && (
                  <div className="p-3 space-y-2.5">
                    {diagnoseLoading && (
                      <div className="flex items-center gap-2 text-[11px] text-blue-600">
                        <Loader2 className="w-3.5 h-3.5 animate-spin" />
                        AI is analysing the scrape job…
                      </div>
                    )}

                    {diagnoseResult?.error && (
                      <div className="text-[10px] text-red-500 bg-red-50 rounded px-2 py-1">
                        {diagnoseResult.error}
                      </div>
                    )}

                    {diagnoseResult && !diagnoseLoading && (() => {
                      const d = diagnoseResult.diagnosis ?? diagnoseResult.fallback;
                      const stats = diagnoseResult.job_stats;
                      const lb = diagnoseResult.level_breakdown;
                      const di = diagnoseResult.deterministic_issues ?? [];
                      const hasCritical = di.some(i => i.severity === "critical");
                      return (
                        <>
                          {/* ── Discovery Health panel ─────────────────────── */}
                          {lb && (
                            <div className="rounded border border-gray-200 overflow-hidden">
                              <div className={`px-2.5 py-1.5 text-[10px] font-semibold flex items-center gap-1.5 ${hasCritical ? "bg-red-50 text-red-800 border-b border-red-200" : "bg-gray-50 text-gray-700 border-b border-gray-200"}`}>
                                {hasCritical
                                  ? <><AlertTriangle className="w-3 h-3 text-red-500" /> Discovery Health — Issues Found</>
                                  : <><CheckCheck className="w-3 h-3 text-green-500" /> Discovery Health</>
                                }
                              </div>
                              {([
                                { label: "Undergraduate courses", key: "undergraduate" as const },
                                { label: "Postgraduate courses",  key: "postgraduate"  as const },
                                { label: "Research programmes",   key: "research"      as const },
                              ] as const).map(({ label, key }) => {
                                const count = lb[key];
                                const isMissing = di.some(i => i.check === `${key}_count_zero`);
                                return (
                                  <div key={key} className={`flex items-center justify-between px-2.5 py-1.5 text-[10px] border-b border-gray-100 last:border-0 ${isMissing ? "bg-red-50" : "bg-white"}`}>
                                    <span className="text-gray-700">{label}</span>
                                    {count === 0 ? (
                                      <span className="font-semibold text-red-600 flex items-center gap-1">
                                        <span>❌</span> Missing
                                      </span>
                                    ) : (
                                      <span className="font-semibold text-green-700 flex items-center gap-1">
                                        <span>✅</span> Found {count}
                                      </span>
                                    )}
                                  </div>
                                );
                              })}
                              {(lb.other + lb.unknown) > 0 && (
                                <div className="flex items-center justify-between px-2.5 py-1.5 text-[10px] bg-white text-gray-500">
                                  <span>Other / unclassified</span>
                                  <span className="font-semibold">{lb.other + lb.unknown}</span>
                                </div>
                              )}
                            </div>
                          )}

                          {/* ── Deterministic critical issues ──────────────── */}
                          {di.length > 0 && (
                            <div className="space-y-1.5">
                              <p className="text-[10px] font-semibold text-red-600 uppercase tracking-wide flex items-center gap-1">
                                <AlertTriangle className="w-3 h-3" /> Critical Issues Found
                              </p>
                              {di.map((issue, i) => (
                                <div key={i} className="rounded px-2.5 py-2 border-l-2 border-red-500 bg-red-50 space-y-1">
                                  <div className="font-semibold text-red-800 text-[11px]">❌ {issue.issue}</div>
                                  <div className="text-red-700 text-[10px] leading-relaxed">{issue.detail}</div>
                                  {issue.potential_causes && issue.potential_causes.length > 0 && (
                                    <div className="pt-0.5">
                                      <p className="text-[9px] font-semibold text-red-500 uppercase tracking-wide mb-0.5">Potential causes</p>
                                      <ul className="space-y-0.5">
                                        {issue.potential_causes.map((c, j) => (
                                          <li key={j} className="text-[10px] text-red-600 flex items-start gap-1">
                                            <span className="shrink-0 mt-0.5">•</span>
                                            <span>{c}</span>
                                          </li>
                                        ))}
                                      </ul>
                                    </div>
                                  )}
                                  {issue.filter_config_changed_since_run && issue.recipe_patch_description && (
                                    <p className="mt-1.5 pt-1.5 border-t border-red-200 text-[9px] text-red-600 leading-snug">
                                      <span className="font-semibold">Safety hold: </span>{issue.recipe_patch_description}
                                    </p>
                                  )}
                                  {issue.recipe_patch && (
                                    <div className="mt-1.5 pt-1.5 border-t border-red-200">
                                      {issue.recipe_patch_description && (
                                        <p className="text-[9px] text-red-600 mb-1 leading-snug">
                                          <span className="font-semibold">Quick fix: </span>{issue.recipe_patch_description}
                                        </p>
                                      )}
                                      <button
                                        onClick={() => applyFix(
                                          diagnoseResult!.job_id,
                                          issue.recipe_patch!,
                                          diagnoseResult!.filter_config_snapshot,
                                          diagnoseResult!.filter_config_fingerprint,
                                        )}
                                        disabled={applyingFix || fixApplied}
                                        className="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[10px] font-semibold bg-red-600 text-white hover:bg-red-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
                                      >
                                        {applyingFix ? (
                                          <><Loader2 className="w-2.5 h-2.5 animate-spin" /> Applying…</>
                                        ) : fixApplied ? (
                                          <><CheckCheck className="w-2.5 h-2.5" /> Applied</>
                                        ) : (
                                          <>⚡ Apply Advanced Fix</>
                                        )}
                                      </button>
                                    </div>
                                  )}
                                </div>
                              ))}
                            </div>
                          )}

                          {/* Stats row */}
                          {stats && (
                            <div className="flex items-center gap-3 flex-wrap text-[10px] text-gray-500 border-b border-gray-100 pb-2">
                              <span>Found: <strong className="text-gray-700">{stats.total_found}</strong></span>
                              <span>Staged: <strong className="text-green-700">{stats.imported}</strong></span>
                              <span>Errors: <strong className="text-red-600">{stats.errors}</strong></span>
                              <span>Completeness: <strong className={stats.avg_completeness_pct >= 85 ? "text-green-700" : "text-amber-700"}>{stats.avg_completeness_pct}%</strong></span>
                              {diagnoseResult.bad_location_samples && diagnoseResult.bad_location_samples.length > 0 && (
                                <span className="text-orange-600 flex items-center gap-0.5">
                                  <AlertTriangle className="w-2.5 h-2.5" />
                                  {diagnoseResult.bad_location_samples.length} nav-text location(s) detected
                                </span>
                              )}
                            </div>
                          )}

                          {/* AI summary (shown below deterministic issues) */}
                          {d?.summary && (
                            <p className="text-[11px] text-gray-700 leading-relaxed">{d.summary}</p>
                          )}

                          {/* Root causes */}
                          {d?.root_causes && d.root_causes.length > 0 && (
                            <div className="space-y-1.5">
                              <p className="text-[10px] font-semibold text-gray-500 uppercase tracking-wide">Root Causes</p>
                              {d.root_causes.map((rc, i) => (
                                <div key={i} className={`rounded px-2 py-1.5 text-[10px] border-l-2 ${
                                  rc.severity === "high" ? "border-red-400 bg-red-50" :
                                  rc.severity === "medium" ? "border-amber-400 bg-amber-50" :
                                  "border-gray-300 bg-gray-50"
                                }`}>
                                  <div className="font-semibold text-gray-800 mb-0.5">{rc.issue}</div>
                                  <div className="text-gray-600 leading-relaxed">{rc.explanation}</div>
                                </div>
                              ))}
                            </div>
                          )}

                          {/* Recommended actions */}
                          {d?.recommended_actions && d.recommended_actions.length > 0 && (
                            <div className="space-y-1">
                              <p className="text-[10px] font-semibold text-gray-500 uppercase tracking-wide">Recommended Actions</p>
                              {d.recommended_actions.map((a, i) => {
                                const isPlatformBug = a.fix_type === "platform_bug";
                                const requiresDeveloper = isPlatformBug || /recipe editor|field selector|css\/xpath|regex|yaml|configur(?:e|ation)|scrape logs/i.test(`${a.action} ${a.detail}`);
                                return (
                                  <div key={i} className={`flex items-start gap-2 text-[10px] px-2 py-1.5 rounded border ${isPlatformBug ? "bg-slate-50 border-slate-200" : "bg-gray-50 border-gray-100"}`}>
                                    <div className={`shrink-0 mt-0.5 ${isPlatformBug ? "text-slate-400" : a.auto_fixable ? "text-green-500" : "text-gray-400"}`}>
                                      {isPlatformBug ? <span className="text-[10px]">🔧</span> : a.auto_fixable ? <CheckCheck className="w-3 h-3" /> : <AlertTriangle className="w-3 h-3" />}
                                    </div>
                                    <div className="flex-1 min-w-0">
                                      <div className="font-semibold text-gray-700 mb-0.5 flex items-center gap-1">
                                        {requiresDeveloper ? "Provide an official course page" : a.action}
                                        {!requiresDeveloper && a.auto_fixable && (
                                          <span className="text-[9px] bg-green-100 text-green-700 px-1 py-0.5 rounded">config fix</span>
                                        )}
                                      </div>
                                      <div className="text-gray-500 leading-relaxed">
                                        {requiresDeveloper
                                          ? "Submit the exact official course page so the system can check it and retry. No settings changes are needed."
                                          : a.detail}
                                      </div>
                                      {requiresDeveloper && (
                                        <button type="button" onClick={openOfficialCourseReport} className="mt-1 font-semibold text-violet-700 underline">
                                          Report official course URL
                                        </button>
                                      )}
                                    </div>
                                  </div>
                                );
                              })}
                            </div>
                          )}

                          {/* Verdicts */}
                          {(d?.discovery_verdict || d?.location_verdict) && (
                            <div className="flex items-center gap-2 text-[10px] text-gray-400 border-t border-gray-100 pt-2 flex-wrap">
                              {d.discovery_verdict && (
                                <span className={`px-1.5 py-0.5 rounded ${
                                  d.discovery_verdict === "ok" ? "bg-green-100 text-green-700" : "bg-amber-100 text-amber-700"
                                }`}>
                                  Discovery: {d.discovery_verdict.replace(/_/g, " ")}
                                </span>
                              )}
                              {d.location_verdict && (
                                <span className={`px-1.5 py-0.5 rounded ${
                                  d.location_verdict === "ok" ? "bg-green-100 text-green-700" : "bg-orange-100 text-orange-700"
                                }`}>
                                  Location: {d.location_verdict.replace(/_/g, " ")}
                                </span>
                              )}
                            </div>
                          )}

                          {/* AI suggested config fix */}
                          {(() => {
                            const sc = diagnoseResult?.suggested_config;
                            const hasSc = sc && Object.keys(sc).length > 0;
                            if (!hasSc) return null;
                            return (
                              <div className="rounded border border-green-200 bg-green-50 p-2 space-y-1.5">
                                <p className="text-[10px] font-semibold text-green-800 flex items-center gap-1">
                                  <Zap className="w-2.5 h-2.5" /> AI has suggested config changes
                                </p>
                                <pre className="text-[9px] bg-white border border-green-100 rounded p-1.5 overflow-auto max-h-[100px] text-gray-700 font-mono leading-relaxed">
                                  {JSON.stringify(sc, null, 2)}
                                </pre>
                                <div className="flex items-center gap-1.5">
                                  {fixApplied ? (
                                    <span className="text-[10px] text-green-700 flex items-center gap-1">
                                      <CheckCheck className="w-3 h-3" /> Config saved — validate with Test Discovery to confirm
                                    </span>
                                  ) : (
                                    <button
                                      type="button"
                                       onClick={() => applyFix(
                                         completedJobId!,
                                         sc as Record<string, unknown>,
                                         diagnoseResult?.filter_config_snapshot,
                                         diagnoseResult?.filter_config_fingerprint,
                                       )}
                                      disabled={applyingFix}
                                      className="text-[10px] bg-green-600 hover:bg-green-700 text-white px-2 py-1 rounded flex items-center gap-1 disabled:opacity-50"
                                    >
                                      {applyingFix ? <Loader2 className="w-2.5 h-2.5 animate-spin" /> : <CheckCheck className="w-2.5 h-2.5" />}
                                      Apply AI Fix
                                    </button>
                                  )}
                                </div>
                              </div>
                            );
                          })()}

                          {/* Re-run diagnosis + Auto Repair + Open Scrape Agent */}
                          <div className="flex items-center gap-2 pt-1 border-t border-gray-100 flex-wrap">
                            <button
                              type="button"
                              onClick={() => fetchDiagnose(completedJobId!)}
                              disabled={diagnoseLoading}
                              className="text-[10px] text-blue-500 hover:text-blue-700 disabled:opacity-50 flex items-center gap-1"
                            >
                              <Bot className="w-3 h-3" /> Re-run diagnosis
                            </button>
                            <button
                              type="button"
                              onClick={handleAiRepair}
                              disabled={aiRepairLoading || aiRepairPolling}
                              title="Tests bounded repairs against official live sources, saves only validated config, and runs one automatic verification scrape."
                              className="text-[10px] bg-violet-600 hover:bg-violet-700 text-white px-2 py-1 rounded flex items-center gap-1 disabled:opacity-50 font-semibold"
                            >
                              {(aiRepairLoading || aiRepairPolling)
                                ? <Loader2 className="w-2.5 h-2.5 animate-spin" />
                                : <Zap className="w-2.5 h-2.5" />
                              }
                              {aiRepairPolling
                                ? `One-click AI repair… (attempt ${aiRepairSession?.current_attempt ?? 0}/${aiRepairSession?.max_attempts ?? aiRepairSession?.autonomous?.limits?.max_attempts ?? 5})`
                                : aiRepairSession?.autonomous?.phase === "blocked"
                                  && (aiRepairSession.live_probe?.course_pages ?? 0) === 0
                                  ? "Retry automatic repair" : "One-click AI repair"}
                            </button>
                            {(diagnoseResult?.university_id || (selectedUni && selectedUni !== ALL)) && (
                              <a
                                href={`/universities/${diagnoseResult?.university_id || selectedUni}/scrape-agent`}
                                className="text-[10px] text-purple-600 hover:text-purple-800 flex items-center gap-1 ml-auto"
                              >
                                <Bot className="w-3 h-3" /> Open Scrape Fix Agent →
                              </a>
                            )}
                          </div>

                          {aiRepairSession?.autonomous && (
                            <AiRepairProgress
                              autonomous={aiRepairSession.autonomous}
                              liveProbe={aiRepairSession.live_probe}
                              currentAttempt={aiRepairSession.current_attempt}
                              maxAttempts={aiRepairSession.max_attempts}
                              audienceReviews={aiRepairSession.audience_reviews}
                              onOpenVerificationJob={jobId => onReviewReady(jobId, uniName, true)}
                              onReportOfficialCourse={openOfficialCourseReport}
                            />
                          )}
                          {aiRepairSession?.autonomous?.phase === "needs_review"
                            && aiRepairSession.status === "completed"
                            && selectedUni !== ALL
                            && universities.some(university => String(university.id) === selectedUni)
                            && isAruOfficialScrapeUrl(scrapeUrl)
                            && (
                              <div className="rounded border border-amber-200 bg-amber-50 p-2.5 space-y-1.5">
                                <p className="text-[10px] leading-relaxed text-amber-900">
                                  The bounded repair check is not proof of full catalogue coverage. A fresh review-only discovery can inspect the known catalogue; it cannot certify full coverage or run automatic repair. Existing data is preserved: nothing is published or removed.
                                </p>
                                {can("scraping.trigger") ? (
                                  <Button
                                    type="button"
                                    onClick={() => void handleStart({
                                      fullCatalogueReviewOnly: true,
                                      fastMode: false,
                                    })}
                                    disabled={scraping || aiRepairLoading || aiRepairPolling}
                                    size="sm"
                                    className="bg-amber-700 hover:bg-amber-800"
                                  >
                                    <RefreshCw className="w-3.5 h-3.5 mr-1.5" />
                                    Review full known catalogue
                                  </Button>
                                ) : (
                                  <p className="text-[10px] text-amber-900">
                                    You do not have permission to start a catalogue review.
                                  </p>
                                )}
                              </div>
                            )}

                           {aiRepairLoading && !aiRepairSession && (
                             <div className="mt-2 flex items-center gap-1.5 rounded border border-violet-200 bg-violet-50 px-2.5 py-2 text-[10px] text-violet-700">
                               <Loader2 className="h-3 w-3 animate-spin" />
                               Starting a new repair session…
                             </div>
                           )}

                          {/* ── AI Repair Log ─────────────────────────────── */}
                          {aiRepairSession && aiRepairSession.status !== "not_started" && showAiRepairLog && (
                            <div className="mt-2 rounded border border-violet-200 overflow-hidden">
                              <button
                                type="button"
                                className="w-full flex items-center justify-between px-2.5 py-1.5 bg-violet-50 hover:bg-violet-100 transition-colors"
                                onClick={() => setShowAiRepairLog(v => !v)}
                              >
                                <div className="flex items-center gap-1.5">
                                  <Zap className="w-3 h-3 text-violet-600" />
                                   <span className="text-[10px] font-semibold text-violet-800">
                                     {aiRepairViewKind === "saved"
                                       && (aiRepairSession.status === "completed" || aiRepairSession.status === "failed")
                                       ? `Saved repair result · ${
                                           aiRepairSession.completed_at || aiRepairSession.started_at
                                             ? new Date(aiRepairSession.completed_at ?? aiRepairSession.started_at!).toLocaleString()
                                             : "timestamp unavailable"
                                         }`
                                       : "AI Repair Agent Log"}
                                   </span>
                                  {aiRepairPolling && <Loader2 className="w-2.5 h-2.5 animate-spin text-violet-400" />}
                                  {aiRepairSession.status === "completed" && aiRepairSession.autonomous?.phase === "verified" && (
                                    <span className="text-[9px] bg-green-100 text-green-700 px-1.5 py-0.5 rounded-full">Sample verified</span>
                                  )}
                                  {aiRepairSession.status === "completed" && aiRepairSession.autonomous?.phase === "needs_review" && (
                                    <span className="text-[9px] bg-amber-100 text-amber-800 px-1.5 py-0.5 rounded-full">Needs review</span>
                                  )}
                                  {aiRepairSession.status === "completed" && aiRepairSession.autonomous?.phase === "blocked" && (
                                    <span className="text-[9px] bg-red-100 text-red-700 px-1.5 py-0.5 rounded-full">Blocked</span>
                                  )}
                                  {aiRepairSession.status === "completed" && !aiRepairSession.autonomous && (
                                    <span className="text-[9px] bg-gray-100 text-gray-700 px-1.5 py-0.5 rounded-full">Completed</span>
                                  )}
                                  {aiRepairSession.status === "failed" && (() => {
                                    const short = shortRepairError(aiRepairSession.error);
                                    return (
                                      <span className="flex items-center gap-1">
                                        <span className="text-[9px] bg-red-100 text-red-700 px-1.5 py-0.5 rounded-full">Failed</span>
                                        {short && <span className="text-[9px] text-red-600 truncate max-w-[220px]" title={short}>{short}</span>}
                                      </span>
                                    );
                                  })()}
                                   {(aiRepairSession.status === "queued" || aiRepairSession.status === "starting" || aiRepairSession.status === "running") && (
                                    <span className="text-[9px] bg-violet-100 text-violet-700 px-1.5 py-0.5 rounded-full">Running</span>
                                  )}
                                </div>
                                <span className="text-[9px] text-violet-500">
                                  {aiRepairSession.attempts.length}/{aiRepairSession.max_attempts ?? aiRepairSession.autonomous?.limits?.max_attempts ?? 5} attempts
                                </span>
                              </button>

                              <div className="p-2.5 space-y-2">
                                {aiRepairRuns.length > 1 && (
                                  <label className="flex items-center justify-between gap-2 text-[9px] text-violet-700">
                                    <span className="font-semibold">Compare repair runs</span>
                                    <select
                                      aria-label="Compare repair runs"
                                      value={selectedAiRepairRunId ?? aiRepairSession.session_id}
                                      onChange={(event) => {
                                         const sessionId = event.target.value;
                                         setSelectedAiRepairRunId(sessionId);
                                         setAiRepairViewKind(
                                           sessionId === liveAiRepairSessionIdRef.current ? "live" : "saved"
                                         );
                                      }}
                                      disabled={aiRepairPolling}
                                      className="max-w-[240px] rounded border border-violet-200 bg-white px-1.5 py-1 text-[9px] text-gray-700 disabled:opacity-60"
                                    >
                                      {aiRepairRuns.map((run, index) => (
                                        <option key={run.session_id} value={run.session_id}>
                                          {`Run ${index + 1} · ${run.status} · ${run.started_at ? new Date(run.started_at).toLocaleString() : "not started"}`}
                                        </option>
                                      ))}
                                    </select>
                                  </label>
                                )}
                                {/* Status + verdict */}
                                 {(aiRepairSession.status === "queued" || aiRepairSession.status === "starting") && (
                                  <div className="flex items-center gap-1.5 text-[10px] text-violet-600">
                                    <Loader2 className="w-3 h-3 animate-spin" />
                                     {aiRepairSession.status === "queued"
                                       ? "AI repair agent is queued — waiting for a Celery worker…"
                                       : "AI repair agent is starting…"}
                                  </div>
                                )}
                                {aiRepairSession.status === "running" && (
                                  <div className="flex items-center gap-1.5 text-[10px] text-violet-600">
                                    <Loader2 className="w-3 h-3 animate-spin" />
                                    Running attempt {aiRepairSession.current_attempt} of {aiRepairSession.max_attempts ?? aiRepairSession.autonomous?.limits?.max_attempts ?? 5}…
                                  </div>
                                )}
                                {aiRepairSession.final_verdict && (
                                  <div className={`text-[10px] rounded px-2 py-1.5 leading-relaxed ${
                                    aiRepairSession.status === "completed" && aiRepairSession.autonomous?.phase === "verified"
                                      ? "bg-green-50 border border-green-200 text-green-800"
                                      : aiRepairSession.autonomous?.phase === "needs_review"
                                        ? "bg-amber-50 border border-amber-200 text-amber-800"
                                        : "bg-red-50 border border-red-200 text-red-800"
                                  }`}>
                                    <strong>Verdict:</strong> {aiRepairSession.final_verdict}
                                  </div>
                                )}
                                {aiRepairSession.error && (() => {
                                  const short = shortRepairError(aiRepairSession.error);
                                  const isTruncated = aiRepairSession.error.length > short.length + 5;
                                  return (
                                    <div className="text-[10px] bg-red-50 border border-red-200 text-red-700 rounded px-2 py-1.5 space-y-1">
                                      <div><strong>Reason:</strong> {short || aiRepairSession.error}</div>
                                      {isTruncated && (
                                        <details className="mt-0.5">
                                          <summary className="cursor-pointer text-red-400 hover:text-red-600 select-none">
                                            Show full error
                                          </summary>
                                          <pre className="mt-1 text-[9px] whitespace-pre-wrap break-all text-red-600 leading-relaxed">
                                            {aiRepairSession.error}
                                          </pre>
                                        </details>
                                      )}
                                    </div>
                                  );
                                })()}
                                {aiRepairSession.rollback_status && (
                                  <div className={`text-[9px] rounded border px-2 py-1 ${
                                    aiRepairSession.rollback_status === "restored"
                                      ? "bg-green-50 border-green-200 text-green-700"
                                      : aiRepairSession.rollback_status === "failed"
                                      ? "bg-red-50 border-red-200 text-red-700"
                                      : "bg-gray-50 border-gray-200 text-gray-600"
                                  }`}>
                                    Rollback status: {
                                      aiRepairSession.rollback_status === "restored"
                                        ? "previous scraper config restored"
                                        : aiRepairSession.rollback_status === "failed"
                                        ? "rollback blocked to protect a newer config change"
                                        : "config unchanged"
                                    }
                                  </div>
                                )}
                                {aiRepairSession.source === "durable_audit" && (() => {
                                  const refs = aiRepairSession.snapshot_refs ?? [];
                                  const counts = aiRepairSession.snapshot_reference_counts ?? {
                                    available: refs.filter(ref => ref.availability === "available").length,
                                    expired: refs.filter(ref => ref.availability === "expired").length,
                                    missing: refs.filter(ref => ref.availability === "missing").length,
                                    unavailable: refs.filter(ref => ref.availability === "unavailable").length,
                                  };
                                  return (
                                    <div className="space-y-1.5 text-[9px] text-gray-500">
                                      <div>
                                        Loaded from the permanent repair audit.
                                        {refs.length > 0 &&
                                          ` ${refs.length} stored page snapshot reference(s) retained.`}
                                      </div>
                                      {refs.length > 0 && (
                                        <div className="flex flex-wrap gap-1">
                                          {counts.available > 0 && (
                                            <span className="rounded bg-emerald-100 px-1.5 py-0.5 font-medium text-emerald-700">
                                              {counts.available} source page{counts.available === 1 ? "" : "s"} available
                                            </span>
                                          )}
                                          {counts.expired > 0 && (
                                            <span className="rounded bg-amber-100 px-1.5 py-0.5 font-medium text-amber-800">
                                              {counts.expired} source page{counts.expired === 1 ? "" : "s"} expired
                                            </span>
                                          )}
                                          {counts.missing > 0 && (
                                            <span className="rounded bg-red-100 px-1.5 py-0.5 font-medium text-red-700">
                                              {counts.missing} source page{counts.missing === 1 ? "" : "s"} missing
                                            </span>
                                          )}
                                          {counts.unavailable > 0 && (
                                            <span className="rounded bg-gray-100 px-1.5 py-0.5 font-medium text-gray-600">
                                              {counts.unavailable} source status unavailable
                                            </span>
                                          )}
                                        </div>
                                      )}
                                      {(counts.expired > 0 || counts.missing > 0) && (
                                        <div className="flex items-start gap-1 rounded border border-amber-200 bg-amber-50 px-2 py-1 text-amber-800">
                                          <AlertTriangle className="mt-0.5 h-2.5 w-2.5 shrink-0" />
                                          <span>
                                            Stored source content is no longer available. Compact before/after repair evidence is still preserved.
                                          </span>
                                        </div>
                                      )}
                                      {refs.length > 0 && (
                                        <div className="flex flex-wrap gap-x-2 gap-y-1">
                                          {refs.map((ref, index) => {
                                            const canView = ref.availability === "available"
                                              && ["html", "repair", "ai_prompt"].includes(ref.type);
                                            return canView ? (
                                              <a
                                                key={`${ref.snapshot_id ?? "invalid"}-${index}`}
                                                href={`/api/scrape/snapshot/text/${ref.snapshot_id}`}
                                                target="_blank"
                                                rel="noreferrer"
                                                title={ref.url}
                                                className="font-medium text-violet-700 underline underline-offset-2 hover:text-violet-900"
                                              >
                                                View stored source
                                              </a>
                                            ) : (
                                              <span
                                                key={`${ref.snapshot_id ?? "invalid"}-${index}`}
                                                title={ref.url}
                                                className={ref.availability === "expired" ? "text-amber-700" : "text-gray-400"}
                                              >
                                                Source {ref.availability ?? "status unknown"}
                                              </span>
                                            );
                                          })}
                                        </div>
                                      )}
                                    </div>
                                  );
                                })()}

                                {/* Attempt cards */}
                                {aiRepairSession.attempts.map((att, i) => {
                                  // Failed attempts can terminate before simulation/validation
                                  // populates these arrays. Keep their errors visible without
                                  // treating missing evidence as an accepted repair.
                                  const patchesApplied = att.patches_applied ?? [];
                                  const validationErrors = att.validation_errors ?? [];
                                  const rescuedSample = att.rescued_sample ?? [];
                                  const recipePatchApplied = att.recipe_patch_applied ?? [];
                                  const sc       = att.success_criteria;
                                  const fills     = att.predicted_fills    ?? {};
                                  const qb        = att.quality_before     ?? {} as QualityMetrics;
                                  const qp        = att.quality_predicted  ?? {} as QualityMetrics;
                                  const qa        = att.quality_after;
                                  const overall   = sc?.overall_ok ?? false;
                                  const passN     = sc?.criteria_pass ?? 0;
                                  const phase     = att.phase ?? "discovery";
                                  const rescanned = att.courses_rescanned ?? 0;

                                  type MetricRow = { label: string; before: number; after: number; unit?: string; lowerIsBetter?: boolean };
                                  const metrics: MetricRow[] = [
                                    { label: "Discovery drop",  before: qb.drop_rate      ?? 0, after: qp.drop_rate      ?? 0, unit: "%",  lowerIsBetter: true  },
                                    { label: "Fee fill",        before: qb.fee_pct        ?? 0, after: qp.fee_pct        ?? 0, unit: "%" },
                                    { label: "IELTS fill",      before: qb.ielts_pct      ?? 0, after: qp.ielts_pct      ?? 0, unit: "%" },
                                    { label: "Intakes fill",    before: qb.intakes_pct    ?? 0, after: qp.intakes_pct    ?? 0, unit: "%" },
                                    { label: "Location fill",   before: qb.location_pct   ?? 0, after: qp.location_pct   ?? 0, unit: "%" },
                                    { label: "Degree level",    before: qb.degree_level_pct ?? 0, after: qp.degree_level_pct ?? 0, unit: "%" },
                                    { label: "Study mode",      before: qb.mode_pct       ?? 0, after: qp.mode_pct       ?? 0, unit: "%" },
                                  ];
                                  const hasQuality = att.quality_before != null && att.quality_after != null;
                                  const qualityFields: { key: keyof QualitySnapshot; label: string }[] = [
                                    { key: "fee_pct",          label: "Fee" },
                                    { key: "ielts_pct",        label: "IELTS" },
                                    { key: "intakes_pct",      label: "Intakes" },
                                    { key: "location_pct",     label: "Location" },
                                    { key: "degree_level_pct", label: "Degree" },
                                    { key: "mode_pct",         label: "Mode" },
                                    { key: "duration_pct",     label: "Duration" },
                                  ];
                                  const criteriaItems: { key: keyof SuccessCriteria; label: string }[] = [
                                    { key: "discovery_ok",   label: "Discovery" },
                                    { key: "fee_ok",         label: "Fees" },
                                    { key: "ielts_ok",       label: "IELTS" },
                                    { key: "location_ok",    label: "Location" },
                                    { key: "mode_ok",        label: "Study Mode" },
                                    { key: "degree_level_ok", label: "Degree Level" },
                                  ];
                                  return (
                                    <div key={i} className={`rounded border text-[10px] overflow-hidden ${
                                      overall ? "border-green-200" : "border-gray-200"
                                    }`}>
                                      {/* ── Header ── */}
                                      <div className={`flex items-center justify-between px-2 py-1 font-semibold ${
                                        overall ? "bg-green-50 text-green-800" : "bg-gray-50 text-gray-700"
                                      }`}>
                                        <span className="flex items-center gap-1.5">
                                          Repair #{att.attempt_number} — {att.root_cause}
                                          <span className={`text-[8px] font-medium px-1.5 py-0.5 rounded-full border ${
                                            phase === "extraction"
                                              ? "bg-teal-50 border-teal-200 text-teal-700"
                                              : "bg-blue-50 border-blue-200 text-blue-700"
                                          }`}>
                                            {phase}
                                          </span>
                                        </span>
                                        <div className="flex items-center gap-1.5">
                                          {sc && (
                                            <span className={`text-[8px] font-bold px-1.5 py-0.5 rounded-full ${
                                              overall
                                                ? "bg-green-200 text-green-800"
                                                : passN >= 3 ? "bg-amber-100 text-amber-800"
                                                : "bg-gray-200 text-gray-600"
                                            }`}>
                                              {passN}/6 criteria
                                            </span>
                                          )}
                                          <span className="text-[9px] font-normal opacity-60">
                                            {att.confidence}% conf
                                          </span>
                                        </div>
                                      </div>

                                      <div className="px-2 py-1.5 space-y-1.5 bg-white">
                                        {/* ── Diagnosis ── */}
                                        <p className="text-gray-800 font-medium">{att.diagnosis}</p>
                                        <p className="text-gray-500 leading-relaxed">{att.explanation}</p>

                                        {/* ── Patches applied ── */}
                                        {patchesApplied.length > 0 && (
                                          <div className="mt-1">
                                            <span className="text-[9px] font-semibold text-gray-500 uppercase tracking-wide">Patches applied</span>
                                            {patchesApplied.map((p, j) => {
                                              const isDiscovery = p.section === "discovery";
                                              const isRecipe    = p.section === "recipe";
                                              return (
                                                <div key={j} className={`mt-0.5 font-mono text-[9px] rounded px-1.5 py-1 border ${
                                                  isDiscovery ? "bg-violet-50 border-violet-100"
                                                    : isRecipe ? "bg-teal-50 border-teal-100"
                                                    : "bg-amber-50 border-amber-100"
                                                }`}>
                                                  <span className={`font-semibold text-[8px] uppercase tracking-wide mr-1 px-1 py-0.5 rounded ${
                                                    isDiscovery ? "bg-violet-100 text-violet-700"
                                                      : isRecipe ? "bg-teal-100 text-teal-700"
                                                      : "bg-amber-100 text-amber-700"
                                                  }`}>{p.section}</span>
                                                  <span className={isDiscovery ? "text-violet-700" : isRecipe ? "text-teal-700" : "text-amber-700"}>{p.field}</span>
                                                  {" → "}
                                                  <span className="text-gray-700 break-all">{JSON.stringify(p.new_value)}</span>
                                                </div>
                                              );
                                            })}
                                          </div>
                                        )}

                                        {/* ── Rejected patches ── */}
                                        {validationErrors.length > 0 && (
                                          <div className="mt-1 rounded px-1.5 py-1 bg-red-50 border border-red-100">
                                            <div className="text-[9px] font-semibold text-red-700 mb-0.5 flex items-center gap-1">
                                              <AlertTriangle className="w-2.5 h-2.5" />
                                              {validationErrors.length} patch{validationErrors.length > 1 ? "es" : ""} rejected by safety validator
                                            </div>
                                            {validationErrors.map((err, k) => (
                                              <div key={k} className="font-mono text-[8.5px] text-red-600 break-all mt-0.5">• {err}</div>
                                            ))}
                                          </div>
                                        )}

                                        {att.extraction_validation?.reports.map((report) => (
                                          <div key={report.field} className={`mt-1 rounded border px-1.5 py-1 ${
                                            report.accepted ? "border-green-100 bg-green-50" : "border-red-100 bg-red-50"
                                          }`}>
                                            <div className="flex items-center justify-between text-[9px] font-semibold">
                                              <span>{report.field} · {report.samples_tested} stored samples tested</span>
                                              <span className={report.accepted ? "text-green-700" : "text-red-700"}>
                                                {report.accepted ? `Accepted · +${report.missing_filled} fills` : "Rejected"}
                                              </span>
                                            </div>
                                            {report.rejection_reasons.map((reason) => (
                                              <div key={reason} className="text-[8.5px] text-red-600">• {reason}</div>
                                            ))}
                                            <div className="mt-1 max-h-24 overflow-y-auto space-y-0.5">
                                              {report.samples.map((sample, sampleIndex) => (
                                                <div key={`${sample.url}-${sampleIndex}`} className="bg-white/70 rounded px-1 py-0.5 text-[8px]">
                                                  {sample.url && (
                                                    <a href={sample.url} target="_blank" rel="noreferrer" className="block truncate text-blue-600 hover:underline" title={sample.url}>
                                                      {sample.url}
                                                    </a>
                                                  )}
                                                  <div className="grid grid-cols-[1fr_1fr_auto] gap-1">
                                                    <span className="truncate" title={String(sample.before ?? "Missing")}>Before: {String(sample.before ?? "Missing")}</span>
                                                    <span className="truncate" title={String(sample.after ?? "Missing")}>After: {String(sample.after ?? "Missing")}</span>
                                                    <span className={sample.preserved ? "text-green-700" : "text-red-700"}>
                                                      {sample.preserved ? sample.method : "changed good data"}
                                                    </span>
                                                  </div>
                                                </div>
                                              ))}
                                            </div>
                                          </div>
                                        ))}
                                        {att.rollback_status && (
                                          <div className="text-[8px] text-gray-500">
                                            Rollback status: {att.rollback_status === "unchanged" ? "config unchanged" : att.rollback_status.replaceAll("_", " ")}
                                          </div>
                                        )}

                                        {/* ── Quality before → after table ── */}
                                        {hasQuality && (
                                          <div className="mt-1.5">
                                            <div className="flex items-center justify-between">
                                              <span className="text-[9px] font-semibold text-gray-500 uppercase tracking-wide">
                                                Staged quality unchanged — validation used stored snapshots
                                              </span>
                                              {rescanned > 0 && (
                                                <span className="text-[8px] text-violet-600 font-medium">
                                                  {rescanned} course{rescanned > 1 ? "s" : ""} re-extracted
                                                </span>
                                              )}
                                            </div>
                                            <div className="mt-1 rounded border border-gray-100 overflow-hidden">
                                              <table className="w-full text-[9px]">
                                                <thead>
                                                  <tr className="bg-gray-50 text-gray-500 font-semibold">
                                                    <th className="text-left px-1.5 py-0.5">Metric</th>
                                                    <th className="text-right px-1.5 py-0.5">Before</th>
                                                    <th className="text-right px-1.5 py-0.5">After</th>
                                                    <th className="text-right px-1.5 py-0.5">Δ</th>
                                                  </tr>
                                                </thead>
                                                <tbody>
                                                  {metrics.map((m, mi) => {
                                                    const delta = m.lowerIsBetter ? m.before - m.after : m.after - m.before;
                                                    const changed = Math.abs(delta) >= 1;
                                                    const good   = delta > 0;
                                                    return (
                                                      <tr key={mi} className={mi % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                                                        <td className="px-1.5 py-0.5 text-gray-600">{m.label}</td>
                                                        <td className="px-1.5 py-0.5 text-right text-gray-500">{m.before}{m.unit}</td>
                                                        <td className={`px-1.5 py-0.5 text-right font-medium ${
                                                          changed ? (good ? "text-green-700" : "text-red-600") : "text-gray-400"
                                                        }`}>{m.after}{m.unit}</td>
                                                        <td className={`px-1.5 py-0.5 text-right font-bold ${
                                                          !changed ? "text-gray-300"
                                                          : good ? "text-green-600" : "text-red-500"
                                                        }`}>
                                                          {!changed ? "—" : `${good ? "+" : ""}${m.lowerIsBetter ? -delta : delta}pp`}
                                                        </td>
                                                      </tr>
                                                    );
                                                  })}
                                                </tbody>
                                              </table>
                                            </div>

                                            {/* Predicted fills detail */}
                                            {Object.keys(fills).length > 0 && (
                                              <div className="mt-1 flex flex-wrap gap-1">
                                                {fills.discovery_rescued != null && (
                                                  <span className="text-[8px] bg-violet-50 text-violet-700 border border-violet-100 rounded px-1 py-0.5">
                                                    +{fills.discovery_rescued} URLs rescued
                                                  </span>
                                                )}
                                                {fills.ielts_fills != null && fills.ielts_fills > 0 && (
                                                  <span className="text-[8px] bg-blue-50 text-blue-700 border border-blue-100 rounded px-1 py-0.5">
                                                    +{fills.ielts_fills} IELTS fills
                                                  </span>
                                                )}
                                                {fills.location_junk_removed != null && fills.location_junk_removed > 0 && (
                                                  <span className="text-[8px] bg-orange-50 text-orange-700 border border-orange-100 rounded px-1 py-0.5">
                                                    {fills.location_junk_removed} junk locations cleared
                                                  </span>
                                                )}
                                                {fills.fees_central_page_set && (
                                                  <span className="text-[8px] bg-green-50 text-green-700 border border-green-100 rounded px-1 py-0.5">
                                                    Fee page set — re-run to fill
                                                  </span>
                                                )}
                                                {fills.english_central_page_set && (
                                                  <span className="text-[8px] bg-green-50 text-green-700 border border-green-100 rounded px-1 py-0.5">
                                                    IELTS page set — re-run to fill
                                                  </span>
                                                )}
                                                {fills.online_only_disabled && (
                                                  <span className="text-[8px] bg-amber-50 text-amber-700 border border-amber-100 rounded px-1 py-0.5">
                                                    Online-only filter disabled
                                                  </span>
                                                )}
                                              </div>
                                            )}
                                          </div>
                                        )}

                                        {/* ── URL simulation — rescued sample ── */}
                                        {att.patch_error && !validationErrors.includes(att.patch_error) && (
                                          <p className="text-[9px] text-red-700">
                                            Repair attempt failed: {att.patch_error}
                                          </p>
                                        )}
                                        {rescuedSample.length > 0 && (
                                          <div className="text-[9px] text-green-600 space-y-0.5 mt-0.5">
                                            <span className="text-gray-400 font-semibold uppercase tracking-wide text-[8px]">Rescued URLs</span>
                                            {rescuedSample.map((u, k) => (
                                              <div key={k} className="font-mono truncate">✓ {u}</div>
                                            ))}
                                          </div>
                                        )}

                                        {/* ── Success criteria badges ── */}
                                        {sc && (
                                          <div className="mt-1.5">
                                            <span className="text-[9px] font-semibold text-gray-500 uppercase tracking-wide">Quality criteria</span>
                                            <div className="mt-1 flex flex-wrap gap-1">
                                              {criteriaItems.map(({ key, label }) => {
                                                const pass = sc[key] as boolean;
                                                return (
                                                  <span key={key} className={`text-[8px] font-medium px-1.5 py-0.5 rounded-full border flex items-center gap-0.5 ${
                                                    pass
                                                      ? "bg-green-50 text-green-700 border-green-200"
                                                      : "bg-gray-50 text-gray-400 border-gray-200"
                                                  }`}>
                                                    {pass ? "✓" : "✗"} {label}
                                                  </span>
                                                );
                                              })}
                                            </div>
                                          </div>
                                        )}

                                        {/* ── Patch save status ── */}
                                        <div className="text-[9px] text-gray-400 flex items-center gap-1 pt-0.5 border-t border-gray-50">
                                          {patchesApplied.length === 0
                                            ? <><span className="opacity-60">No patches to save</span></>
                                            : att.patch_applied_ok
                                              ? <><CheckCheck className="w-2.5 h-2.5 text-green-500" /> Config saved to DB + YAML</>
                                              : <><AlertTriangle className="w-2.5 h-2.5 text-amber-500" /> Config save failed{att.patch_error ? `: ${att.patch_error}` : ""}</>

                                          }
                                          {recipePatchApplied.length > 0 && (
                                            <span className="ml-1 text-teal-600">· Recipe: {recipePatchApplied.join(", ")}</span>
                                          )}
                                        </div>
                                      </div>
                                    </div>
                                  );
                                })}

                                {aiRepairSession.status === "completed" && aiRepairSession.attempts.some((attempt) => attempt.patch_applied_ok) && (
                                  <p className="text-[9px] text-gray-500 italic">
                                    A validated URL-filter patch was saved. Click <strong>Re-run scrape</strong> to verify live discovery.
                                  </p>
                                )}
                              </div>
                            </div>
                          )}
                        </>
                      );
                    })()}
                  </div>
                )}
              </div>
            )}

            {/* Full log (scrollable) */}
            <CurrentReviewSummary pendingCount={visiblePendingReviewCount}
              originallyStaged={resultSummary?.imported} runCount={visiblePendingRunCount} />
            <p className="text-xs text-muted-foreground">Original scrape log — historical totals, not the current pending review.</p>
            <div className="relative">
              <div ref={doneLogRef} className="max-h-[600px] overflow-y-auto bg-gray-950 rounded-lg p-2 font-mono text-[10px] leading-relaxed">
                {logs.map((l, i) => (
                  <div key={i} className={`${logColor(l.event, l.phase)} break-words`}>{l.message || l.event}</div>
                ))}
              </div>
              {logs.length > 0 && (
                <button
                  onClick={handleCopyLogs}
                  title="Copy all logs"
                  className="absolute top-1.5 right-1.5 p-1 rounded text-gray-500 hover:text-white hover:bg-gray-700 transition-colors"
                >
                  {copiedLogs ? <Check className="w-3.5 h-3.5 text-green-400" /> : <Copy className="w-3.5 h-3.5" />}
                </button>
              )}
            </div>

            {completedJobId && resultSummary && resultSummary.errors > 0 &&
              (unresolvedCount ?? 0) > 0 &&
              !browserRescueAttempted &&
              logs.some(log => {
                const message = log.message || "";
                return message.includes("skip_browser_rescue=true") ||
                  message.includes("skip_per_course_browser=true");
              }) && (
                <div className="rounded-lg border border-amber-300 bg-amber-50 p-3 space-y-2">
                  <div className="flex items-start gap-2">
                    <AlertTriangle className="w-4 h-4 mt-0.5 shrink-0 text-amber-600" />
                    <div className="text-xs text-amber-900">
                      <p className="font-semibold">Browser rescue was disabled</p>
                      <p className="mt-0.5 text-amber-800">
                        A normal Continue would repeat these fetch failures. Enable all browser recovery paths and retry only the unresolved course URLs.
                      </p>
                    </div>
                  </div>
                  <Button
                    onClick={() => handleContinueUnresolved(true)}
                    disabled={continuingUnresolved}
                    className="w-full bg-amber-600 hover:bg-amber-700 h-9"
                    size="sm"
                  >
                    {continuingUnresolved
                      ? <Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" />
                      : <RefreshCw className="w-3.5 h-3.5 mr-1.5" />}
                    {continuingUnresolved
                      ? "Enabling browser rescue…"
                      : "Enable browser rescue & retry unresolved"}
                  </Button>
                </div>
              )}

            {completedJobId && resultSummary && resultSummary.errors > 0 &&
              (browserRescueAttempted || (
                isContinuationJob &&
                !logs.some(log => {
                  const message = log.message || "";
                  return message.includes("skip_browser_rescue=true") ||
                    message.includes("skip_per_course_browser=true");
                })
              ) || (
                (unresolvedCount ?? 0) > 0 &&
                continuableUnresolvedCount === 0
              )) && (
                <div className="rounded-lg border border-blue-200 bg-blue-50 p-3">
                  <div className="flex items-start gap-2">
                    <CheckCircle2 className="w-4 h-4 mt-0.5 shrink-0 text-blue-600" />
                    <div className="text-xs text-blue-900">
                      <p className="font-semibold">
                        {browserRescueAttempted
                          ? "Browser recovery finished"
                          : isContinuationJob
                            ? "Continuation finished"
                            : "Recovery exhausted"}
                      </p>
                      <p className="mt-0.5 text-blue-800">
                        The remaining pages still could not be fetched. The recovered and previously staged courses are ready for review; another identical retry will not help.
                      </p>
                    </div>
                  </div>
                </div>
              )}

            <div className="flex gap-2">
              {(exhaustedUnresolvedCount ?? 0) > 0 &&
                (continuableUnresolvedCount ?? 0) > 0 && (
                  <p className="self-center text-xs text-slate-600">
                    {exhaustedUnresolvedCount} previously attempted URL{exhaustedUnresolvedCount === 1 ? "" : "s"} excluded.
                  </p>
                )}
              {shouldOfferIdenticalContinuation({
                completedJobId,
                errors: resultSummary?.errors ?? 0,
                unresolvedCount: continuableUnresolvedCount,
                isContinuation: isContinuationJob,
                browserRescueAttempted,
                browserRescueWasBlocked: logs.some(log => {
                  const message = log.message || "";
                  return message.includes("skip_browser_rescue=true") ||
                    message.includes("skip_per_course_browser=true");
                }),
              }) && (
                <Button
                  onClick={() => handleContinueUnresolved(false)}
                  disabled={continuingUnresolved}
                  className="flex-1 bg-blue-600 hover:bg-blue-700 h-9"
                  size="sm"
                  title="Retry only the course URLs that this run left unresolved"
                >
                  {continuingUnresolved
                    ? <Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" />
                    : <Play className="w-3.5 h-3.5 mr-1.5" />}
                  {continuingUnresolved
                    ? "Continuing…"
                    : `Continue ${continuableUnresolvedCount ?? ""} new unresolved`}
                </Button>
              )}
              {completedJobId && hasReviewableCourses(resultSummary, visiblePendingReviewCount) && (
                <Button
                  onClick={() => completedJobId && onReviewReady(completedJobId, uniName, true)}
                  className="flex-1 bg-green-600 hover:bg-green-700 h-9"
                  size="sm"
                >
                  <Eye className="w-3.5 h-3.5 mr-1.5" />
                  {visiblePendingReviewCount === null
                    ? "Review pending courses"
                    : `Review ${visiblePendingReviewCount} Entr${visiblePendingReviewCount === 1 ? "y" : "ies"}`}
                </Button>
              )}
              <Button onClick={resetToIdle} variant="outline" size="sm" className="h-9">
                <RefreshCw className="w-3.5 h-3.5 mr-1.5" />New
              </Button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
