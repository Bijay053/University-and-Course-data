import { Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { AssistantImportStatus } from "./assistant-import-status";
import { AssistantPolicyControls } from "./assistant-policy-editor";
import { AssistantSavedMessage } from "./assistant-saved-message";
import { buildTimeline, clockTime, dayLabel } from "./assistant-timeline";
import { useAssistantHistory } from "./use-assistant-history";
import { AssistantMessageAttachment, AssistantMessageAttachments } from "./assistant-message-attachment";
import { useAssistantAttachments } from "./use-assistant-attachments";
import { AssistantQueuedAttachment } from "./assistant-queued-attachment";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { AlertCircle, ArrowDown, ArrowUp, Bookmark, BookmarkCheck, ExternalLink, FileText, GraduationCap, Loader2, RotateCw, Paperclip, ShieldAlert, Sparkles, Wrench, X } from "lucide-react";
import { DocumentReviewView, type DocumentReview } from "./assistant-document-review";
import { getFetchErrorMessage, readResponseJson } from "@/lib/readResponseJson";
import { useAuth } from "@/context/auth";
import { safeSourceUrl } from "./assistant-safe-url";
import { AssistantMarkdown, CodeBlock } from "./assistant-markdown";
import { CatalogueComparisonView, type CatalogueComparison } from "./assistant-catalogue-comparison";
import { AssistantRepairPreview, type RepairCourseScope, type RepairPreview } from "./assistant-repair-preview";
import { AssistantIntakeConsolidation, type IntakeConsolidation } from "./assistant-intake-consolidation";
import { AssistantCodeRepair, type CodeRepairRef } from "./assistant-code-repair";
import { startVisiblePolling } from "@/lib/visible-polling";
import { PromptSuggestionList, filterSuggestions, mentionAt, useSavedPrompts } from "./assistant-prompt-suggestions";

export { safeSourceUrl };

export type AssistantSource = { url: string; title: string; excerpt: string; page?: number; quoteId?: string };
export type ConfirmHeldCandidate = {
  id: number;
  name: string;
  url: string;
  fee: number | null;
  currency: string | null;
  feeYear: number | null;
  ielts: number | null;
  ieltsMin: number | null;
  duration: string | null;
  location: string | null;
  evidenceUrl: string | null;
};
export type AssistantAction = {
  id: string;
  kind: "runtime_tuning" | "fix_fields" | "repair_catalogue" | "review_courses" | "recover_catalogue" | "scan_catalogue" | "recheck_held" | "confirm_held" | "normalize_review" | "exclude_domestic" | "exclude_online" | "exclude_non_course" | "remove_pending" | "undo_exclusion" | "approve_course" | "staff_location" | "undo_staff_location" | "staff_edit" | "retry_failed" | "document_update" | "merge_intakes" | "undo_intake_merge" | "cleanup_names" | "undo_name_cleanup" | "cleanup_import_duplicates" | "undo_import_cleanup";
  confirmCandidates?: ConfirmHeldCandidate[];
  nameCleanup?: { beforeName: string; afterName: string; intakes: string[] }[];
  requiresConfirmation?: boolean;
  automaticPending?: boolean;
  label: string;
  courseCount: number;
  publishedCount?: number;
  fields: string[];
  state: "proposed" | "starting" | "running" | "completed" | "needs_review" | "error" | "superseded";
  resultSummary?: string;
  valuesChanged?: number;
  verificationOutcome?: { staged: number; processed?: number; skipped?: number; unresolved?: number;
    criticalIssues: number; incompleteFields: string[] };
  courseResults?: { id?: number; url: string; status: string; message: string }[];
  jobId?: string;
  error?: string;
  progress?: { current: number; total: number; status: string; stalled?: boolean; stalledWarning?: string };
  /** recover_catalogue only: server-owned not-recorded candidates (eligibility unverified). */
  courses?: { url: string; title: string }[];
  courseScope?: RepairCourseScope[];
  repairPreview?: RepairPreview[];
  intakeConsolidation?: IntakeConsolidation;
  intakeConsolidations?: IntakeConsolidation[];
  blockedIntakeConsolidations?: IntakeConsolidation[];
};
export const RECOVER_MAX = 20;
export type AssistantActivity = {
  id: string;
  at: string;
  label: string;
  detail?: string;
  url?: string;
  status: "running" | "completed" | "error" | "info";
  durationMs?: number;
};
export type AssistantMessage = {
  threadId?: string;
  jobId?: string;
  position?: number;
  role: "user" | "assistant";
  content: string;
  createdAt: string;
  turnId?: string;
  attachment?: { filename: string; contentType: string };
  attachments?: { index: number; filename: string; contentType: string; size: number }[];
  sources?: AssistantSource[];
  actions?: AssistantAction[];
  /** Archived real tool events for the turn this reply concluded. */
  activity?: AssistantActivity[];
  comparison?: CatalogueComparison;
  documentReview?: DocumentReview;
  documentReviews?: { filename: string; review: DocumentReview }[];
  /** Sandbox-validated scraper code repair started by a bug report. */
  codeRepair?: CodeRepairRef;
};
export type AssistantRelatedReview = { jobId: string; courseName: string; status: string };
export type AssistantThread = {
  threadId: string | null;
  universityId?: number | string | null;
  universityName?: string | null;
  status: "idle" | "queued" | "researching" | "ready" | "error";
  phase: string;
  error: string | null;
  messages: AssistantMessage[];
  messageCount?: number;
  /** Real events of the current (in-flight or most recent) turn. */
  activity?: AssistantActivity[];
  turnId?: string | null;
  queuedAt?: string | null;
  startedAt?: string | null;
  updatedAt?: string | null;
  relatedReviews?: AssistantRelatedReview[];
  reviewCounts?: { providerPendingRows: number; thisJobPendingRows: number; pendingByJob: {jobId: string; pendingRows: number}[] };
};

export type ScrapePromptAssistantProps = {
  jobId: string;
  onChanged?: () => void;
  disabled?: boolean;
  /** Open the course review for a job (e.g. a catalogue-repair verification child). Parent must guard unsaved edits. */
  onReviewJob?: (jobId: string) => void;
};

export const ASSISTANT_POLL_MS = 1000;
export const ASSISTANT_IDLE_POLL_MS = 15000;
export const MAX_DOCUMENT_BYTES = 2_000_000;
/** Kinds that must never run without an explicit confirmation dialog. */
export function actionNeedsConfirmation(a: AssistantAction): boolean {
  return !!a.requiresConfirmation
    || (a.kind === "fix_fields" && a.requiresConfirmation !== false)
    || ["runtime_tuning", "staff_edit", "staff_location", "undo_staff_location", "document_update", "undo_intake_merge", "cleanup_names", "undo_name_cleanup", "cleanup_import_duplicates", "undo_import_cleanup"].includes(a.kind);
}
export function validateDocument(file: File): string | null {
  const isPdf = file.type === "application/pdf" && /\.pdf$/i.test(file.name);
  const isImage = (file.type === "image/png" && /\.png$/i.test(file.name))
    || (file.type === "image/jpeg" && /\.jpe?g$/i.test(file.name));
  if (!isPdf && !isImage) return "Attach a PDF, PNG or JPEG file.";
  if (isImage && file.size <= 0) return "The selected image is empty.";
  if (isImage && file.size > MAX_DOCUMENT_BYTES) return "Image is larger than the 2 MB (2,000,000 bytes) limit.";
  if (file.size <= 0) return "The selected PDF is empty.";
  if (file.size > MAX_DOCUMENT_BYTES) return "PDF is larger than the 2 MB (2,000,000 bytes) limit.";
  return null;
}
export const AUTO_CORRECTABLE_FIELDS = ["international_fee", "ielts_overall", "duration", "course_location"] as const;
const FIELD_LABELS: Record<string, string> = {
  international_fee: "International fee",
  fee_year: "Fee year",
  ielts_overall: "IELTS overall and bands",
  duration: "Duration",
  course_location: "Course location",
  study_mode: "Study mode",
  study_load: "Study load",
};
const fieldLabel = (f: string) => FIELD_LABELS[f] ?? f.replace(/_/g, " ");
const EXAMPLES = [
  "Which courses from the official catalogue appear to be missing from this scrape?",
  "Why are international fees blank for some postgraduate courses?",
  "Check IELTS overall and band scores against the official English requirements page.",
];
const NEAR_BOTTOM_PX = 96;
const NEAR_TOP_PX = 160;

export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms) || ms < 0) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const s = Math.floor(ms / 1000);
  if (s < 60) return `${(ms / 1000).toFixed(s < 10 ? 1 : 0)}s`;
  return `${Math.floor(s / 60)}m ${s % 60}s`;
}
function parseTime(v?: string | null): number | null {
  if (!v) return null;
  const n = Date.parse(v);
  return Number.isFinite(n) ? n : null;
}
const validEvents = (list: unknown): AssistantActivity[] =>
  Array.isArray(list) ? list.filter((a): a is AssistantActivity => !!a && typeof a.label === "string") : [];

/** Valid related reviews, excluding the current job and duplicate job IDs. */
export function relatedReviewsFor(t: AssistantThread | null, currentJobId: string): AssistantRelatedReview[] {
  const list = t && Array.isArray(t.relatedReviews) ? t.relatedReviews : [];
  const seen = new Set<string>([currentJobId]);
  const out: AssistantRelatedReview[] = [];
  for (const r of list) {
    if (!r || typeof r.jobId !== "string" || !r.jobId || seen.has(r.jobId)) continue;
    seen.add(r.jobId);
    out.push(r);
  }
  return out;
}

const PUBLIC_ACTION_KEYS = ["kind", "state", "label", "fields", "courseCount", "courses", "jobId", "error", "progress"] as const;
/** JSON of the public action fields actually supplied by the server; underscore/private keys are never included. */
export function operationDetailsJson(a: AssistantAction): string {
  const out: Record<string, unknown> = {};
  const src = a as unknown as Record<string, unknown>;
  for (const k of PUBLIC_ACTION_KEYS) if (src[k] !== undefined && src[k] !== null) out[k] = src[k];
  return JSON.stringify(out, null, 2);
}

/** Current-turn events not already archived onto a message (deduped by turn and event id). */
export function currentTurnEvents(t: AssistantThread | null): AssistantActivity[] {
  if (!t) return [];
  const events = validEvents(t.activity);
  if (!events.length) return [];
  if (t.turnId && t.messages.some(m => m.role === "assistant" && m.turnId === t.turnId && validEvents(m.activity).length)) return [];
  const archived = new Set<string>();
  t.messages.forEach(m => validEvents(m.activity).forEach(a => a.id && archived.add(a.id)));
  return events.filter(a => !a.id || !archived.has(a.id));
}

function isActiveThread(t: AssistantThread | null): boolean {
  if (!t) return false;
  if (t.status === "queued" || t.status === "researching") return true;
  if (t.messages.some(m => m.actions?.some(a => a.state === "starting" || a.state === "running"))) return true;
  const current = t.turnId ? t.messages.filter(m => m.turnId === t.turnId) : t.messages.slice(-1);
  return current.some(m => m.actions?.some(a => a.state === "proposed" && a.automaticPending));
}

/** Terminal actions that may have persisted data: completed, or errored after a batch started (jobId set). */
function completedActionIds(t: AssistantThread | null): Set<string> {
  const ids = new Set<string>();
  t?.messages.forEach(m => m.actions?.forEach(a => {
    if (a.state === "completed" || (["error", "needs_review"].includes(a.state) && a.jobId)) ids.add(`${a.id}:${a.state}`);
  }));
  return ids;
}

async function errorFor(res: Response): Promise<string> {
  if (res.status === 401 || res.status === 403) {
    return "You do not have permission to use the scrape assistant for this job.";
  }
  return getFetchErrorMessage(res);
}

const STATUS_TEXT: Record<AssistantActivity["status"], string> = {
  running: "In progress", completed: "Done", error: "Failed", info: "Note",
};

function EventRow({ a, idx }: { a: AssistantActivity; idx: number }) {
  const key = a.id || String(idx);
  const href = a.url ? safeSourceUrl(a.url) : null;
  const detail = a.detail ? String(a.detail) : "";
  const tone = a.status === "error" ? "text-red-700" : a.status === "running" ? "text-teal-900" : "text-slate-700";
  return (
    <li className="relative flex gap-2.5 pl-0.5" data-testid={`activity-item-${key}`} data-status={a.status}>
      <span className="relative z-10 mt-[5px] flex h-3 w-3 shrink-0 items-center justify-center rounded-full bg-[#f6f4ee]" aria-hidden>
        {a.status === "running"
          ? <Loader2 className="h-3 w-3 text-teal-700 motion-safe:animate-spin" />
          : <span className={`h-1.5 w-1.5 rounded-full ${a.status === "error" ? "bg-red-600" : a.status === "completed" ? "bg-teal-700" : "bg-slate-400"}`} />}
      </span>
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex items-baseline gap-2 text-[12.5px]">
          <span className={`min-w-0 flex-1 break-words ${tone}`}>
            <span className="sr-only">{STATUS_TEXT[a.status] ?? "Note"}: </span>{a.label}
          </span>
          {a.status === "error" && <span className="shrink-0 text-[11px] font-medium text-red-700">Failed</span>}
          {typeof a.durationMs === "number" && (
            <span className="shrink-0 font-mono text-[11px] tabular-nums text-slate-500" data-testid={`text-activity-duration-${key}`}>{formatDuration(a.durationMs)}</span>
          )}
        </div>
        {a.url && (href ? (
          <a href={href} target="_blank" rel="noopener noreferrer nofollow"
            className="inline-flex max-w-full items-center gap-1 font-mono text-[11px] text-teal-800 underline decoration-teal-300 underline-offset-2 hover:text-teal-950"
            data-testid={`link-activity-${key}`}>
            <span className="truncate">{href}</span><ExternalLink className="h-3 w-3 shrink-0" aria-hidden />
          </a>
        ) : <span className="text-[11px] text-slate-500">(link unavailable)</span>)}
        {detail && <p className={`whitespace-pre-wrap break-words text-[12px] ${a.status === "error" ? "text-red-700" : "text-slate-600"}`}>{detail}</p>}
      </div>
    </li>
  );
}

function EventList({ events, testId }: { events: AssistantActivity[]; testId: string }) {
  if (!events.length) return null;
  return (
    <ol className="relative space-y-2 before:absolute before:bottom-2 before:left-[7px] before:top-2 before:w-px before:bg-teal-200" aria-label="Assistant tool activity" data-testid={testId}>
      {events.map((a, i) => <EventRow key={a.id || i} a={a} idx={i} />)}
    </ol>
  );
}

export function ScrapePromptAssistant({ jobId, onChanged, disabled, onReviewJob }: ScrapePromptAssistantProps) {
  const { user } = useAuth();
  // History is private per staff member: every cache is keyed by identity + job.
  const identity = user ? `${user.id ?? ""}:${user.email}` : null;
  const viewKey = identity ? `${identity}\u0000${jobId}` : null;
  const [importState, setImportState] = useState<{key: string | null; paused: boolean | null} | null>(null);
  const updateImportStatus = useCallback((paused: boolean | null) => setImportState({key: viewKey, paused}), [viewKey]);
  const importsBlocked = importState?.key !== viewKey || importState?.paused !== false;
  const isImport = (a: AssistantAction) => ["scan_catalogue", "recover_catalogue", "review_courses", "repair_catalogue", "retry_failed"].includes(a.kind);
  const [stored, setStored] = useState<{ key: string; thread: AssistantThread } | null>(null);
  // Render-time guard: a thread from another identity/job is never shown, even for one frame.
  const thread = stored && stored.key === viewKey ? stored.thread : null;
  const [loading, setLoading] = useState(true);
  const [loadErrorState, setLoadError] = useState<{ key: string | null; msg: string } | null>(null);
  const loadError = loadErrorState && loadErrorState.key === viewKey ? loadErrorState.msg : null;
  const [promptState, setPromptState] = useState<{ key: string | null; text: string }>({ key: null, text: "" });
  const prompt = promptState.key === viewKey ? promptState.text : "";
  const setPrompt = (text: string) => setPromptState({ key: viewKeyRef.current, text });
  const [submitting, setSubmitting] = useState(false);
  const [submitErrorState, setSubmitErrorState] = useState<{ key: string | null; msg: string } | null>(null);
  const [confirmSelection, setConfirmSelection] = useState<Record<string, number[]>>({});
  const selectedConfirmIds = (a: AssistantAction) =>
    confirmSelection[a.id] ?? (a.confirmCandidates ?? []).map(c => c.id);
  const toggleConfirmId = (a: AssistantAction, id: number) => {
    const cur = new Set(selectedConfirmIds(a));
    if (cur.has(id)) cur.delete(id); else cur.add(id);
    setConfirmSelection(prev => ({ ...prev, [a.id]: Array.from(cur) }));
  };
  const setAllConfirmIds = (a: AssistantAction, all: boolean) => {
    setConfirmSelection(prev => ({ ...prev, [a.id]: all ? (a.confirmCandidates ?? []).map(c => c.id) : [] }));
  };
  const submitError = submitErrorState && submitErrorState.key === viewKey ? submitErrorState.msg : null;
  const setSubmitError = (msg: string | null) => setSubmitErrorState(msg === null ? null : { key: viewKeyRef.current, msg });
  const [confirmingState, setConfirmingState] = useState<{ key: string | null; action: AssistantAction } | null>(null);
  const confirming = confirmingState && confirmingState.key === viewKey ? confirmingState.action : null;
  const setConfirming = (action: AssistantAction | null) => setConfirmingState(action ? { key: viewKeyRef.current, action } : null);
  const [actionBusy, setActionBusy] = useState(false);
  const [selectedUrls, setSelectedUrls] = useState<string[]>([]);
  const recoverCandidates = (a: AssistantAction | null) =>
    a?.kind === "recover_catalogue" && Array.isArray(a.courses) ? a.courses.filter(c => c && typeof c.url === "string" && c.url) : [];
  const openConfirm = (a: AssistantAction) => {
    setSelectedUrls(recoverCandidates(a).slice(0, RECOVER_MAX).map(c => c.url));
    setConfirming(a);
  };
  const toggleUrl = (url: string) => setSelectedUrls(cur =>
    cur.includes(url) ? cur.filter(u => u !== url) : cur.length >= RECOVER_MAX ? cur : [...cur, url]);
  const [reloadKey, setReloadKey] = useState(0);

  const onChangedRef = useRef(onChanged);
  onChangedRef.current = onChanged;
  const viewKeyRef = useRef(viewKey);
  viewKeyRef.current = viewKey;
  const history = useAssistantHistory(jobId, viewKey);
  const historyRef = useRef(history);
  historyRef.current = history;
  const seenCompleted = useRef<Set<string> | null>(null);
  const mutateAbort = useRef<AbortController | null>(null);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const nearBottom = useRef(true);
  const [showJump, setShowJump] = useState(false);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  // "@" opens prompt suggestions (saved first, then built-in ones).
  const savedPrompts = useSavedPrompts(identity);
  const [mention, setMention] = useState<{ start: number; query: string } | null>(null);
  const [mentionIndex, setMentionIndex] = useState(0);
  const [savedNotice, setSavedNotice] = useState<string | null>(null);
  const suggestions = mention ? filterSuggestions(savedPrompts.prompts, mention.query) : [];
  const updateMention = (text: string, caret: number) => {
    const next = mentionAt(text, caret);
    setMention(next);
    if (!next || next.query !== mention?.query) setMentionIndex(0);
  };
  const pickSuggestion = (text: string) => {
    if (!mention) return;
    const caret = inputRef.current?.selectionStart ?? prompt.length;
    const next = prompt.slice(0, mention.start) + text + prompt.slice(caret);
    setPrompt(next);
    setMention(null);
    const end = mention.start + text.length;
    requestAnimationFrame(() => { inputRef.current?.focus(); inputRef.current?.setSelectionRange(end, end); });
  };
  const saveCurrentPrompt = () => {
    const ok = savedPrompts.save(prompt);
    setSavedNotice(ok ? "Prompt saved. Type @ to use it." : "This prompt is already saved.");
    window.setTimeout(() => setSavedNotice(null), 2500);
  };
  const fileRef = useRef<HTMLInputElement | null>(null);
  const base = `/api/scrape/jobs/${encodeURIComponent(jobId)}/assistant`;
  const uploads = useAssistantAttachments(viewKey, base, validateDocument);
  const { attachments } = uploads;

  const accept = useCallback((forKey: string | null, t: AssistantThread) => {
    if (!forKey || viewKeyRef.current !== forKey) return;
    const done = completedActionIds(t);
    if (seenCompleted.current) {
      let changed = false;
      done.forEach(id => { if (!seenCompleted.current!.has(id)) changed = true; });
      if (changed) onChangedRef.current?.();
    }
    seenCompleted.current = done;
    setStored({ key: forKey, thread: t });
    historyRef.current.retainLive(forKey, t.messages);
  }, []);

  // Reset on job or identity change and load history.
  useEffect(() => {
    setStored(null);
    setLoadError(null);
    setSubmitErrorState(null);
    setConfirmingState(null);
    setPromptState({ key: null, text: "" });
    setActionBusy(false);
    setSubmitting(false);
    setShowJump(false);
    nearBottom.current = true;
    seenCompleted.current = null;
    mutateAbort.current?.abort();
    if (!viewKey) { setLoading(false); return; }
    setLoading(true);
    const forKey = viewKey;
    const ctrl = new AbortController();
    fetch(base, { credentials: "include", signal: ctrl.signal })
      .then(async res => {
        if (!res.ok) throw new Error(await errorFor(res));
        const t = await readResponseJson<AssistantThread>(res);
        if (!t) throw new Error("Assistant returned an empty response.");
        accept(forKey, t);
      })
      .catch(err => {
        if (ctrl.signal.aborted) return;
        setLoadError({ key: forKey, msg: err instanceof Error ? err.message : String(err) });
      })
      .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    return () => ctrl.abort();
  }, [base, viewKey, reloadKey, accept]);

  const active = isActiveThread(thread);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, [active]);

  // Poll while active.
  useEffect(() => {
    if (!viewKey) return;
    const forKey = viewKey;
    return startVisiblePolling(async signal => {
        const res = await fetch(base, { credentials: "include", signal });
        if (!res.ok) throw new Error(await errorFor(res));
        const t = await readResponseJson<AssistantThread>(res);
        if (t && !signal.aborted) {
          setLoadError(null);
          accept(forKey, t);
        }
      }, active ? ASSISTANT_POLL_MS : ASSISTANT_IDLE_POLL_MS, err => {
        setLoadError({ key: forKey, msg: err instanceof Error ? err.message : String(err) });
      });
  }, [active, base, viewKey, accept]);

  useEffect(() => () => mutateAbort.current?.abort(), []);

  const liveEvents = currentTurnEvents(thread);

  // Follow new content only when the reader is already near the bottom.
  const contentSig = thread
    ? `${thread.messages.length}|${thread.status}|${validEvents(thread.activity).map(a => `${a.id}:${a.status}`).join(",")}`
    : "";
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el || !contentSig) return;
    if (nearBottom.current) { el.scrollTop = el.scrollHeight; setShowJump(false); }
    else setShowJump(true);
  }, [contentSig]);

  // Saved pages: open at the latest message, then keep the reader's position when older pages
  // are prepended (including the final page). Never moves a reader who has scrolled away.
  const prevScrollHeight = useRef(0);
  const historySig = `${history.messages.length}|${history.loading}|${history.error ?? ""}|${history.loaded}`;
  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    if (nearBottom.current) el.scrollTop = el.scrollHeight;
    else el.scrollTop += el.scrollHeight - prevScrollHeight.current;
    const h = historyRef.current;
    // Short transcripts cannot scroll, so keep filling until the panel can or history ends.
    if (h.hasMore && !h.loading && !h.error && el.scrollHeight > 0 && el.scrollHeight <= el.clientHeight + NEAR_TOP_PX) h.loadOlder();
  }, [historySig]);
  useLayoutEffect(() => {
    if (scrollRef.current) prevScrollHeight.current = scrollRef.current.scrollHeight;
  });

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    nearBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < NEAR_BOTTOM_PX;
    setShowJump(!nearBottom.current);
    if (el.scrollTop < NEAR_TOP_PX) historyRef.current.loadOlder();
  };
  const jumpToLatest = () => {
    const el = scrollRef.current;
    if (!el) return;
    const reduce = typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    if (typeof el.scrollTo === "function") el.scrollTo({ top: el.scrollHeight, behavior: reduce ? "auto" : "smooth" });
    else el.scrollTop = el.scrollHeight;
    nearBottom.current = true;
    setShowJump(false);
  };

  // Auto-grow composer.
  useLayoutEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 240)}px`;
  }, [prompt, active]);

  const trimmed = prompt.trim() || (attachments.length > 1
    ? "Explain the attached files in the context of this scrape."
    : attachments[0]?.file.type.startsWith("image/")
      ? "Explain the attached image in the context of this scrape." : "");
  const lengthOk = trimmed.length > 0;
  const busy = submitting || active;
  const attachBlocks = attachments.some(a => a.status !== "ready");

  const submit = async () => {
    if (!lengthOk || busy || disabled || !viewKey || attachBlocks) return;
    const sentSeqs = attachments.map(a => a.seq);
    const tokens = attachments.map(a => a.token!);
    const tokenBody = tokens.length > 1 ? { documentTokens: tokens }
      : tokens.length ? { documentToken: tokens[0] } : {};
    setSubmitting(true);
    setSubmitError(null);
    nearBottom.current = true;
    const ctrl = new AbortController();
    mutateAbort.current = ctrl;
    const forKey = viewKey;
    try {
      const res = await fetch(base, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ prompt: trimmed, ...tokenBody }),
        signal: ctrl.signal,
      });
      if (!res.ok) throw new Error(await errorFor(res));
      const t = await readResponseJson<AssistantThread>(res);
      if (!t) throw new Error("Assistant returned an empty response.");
      accept(forKey, t);
      if (viewKeyRef.current === forKey) {
        setPrompt("");
        uploads.clearSent(sentSeqs);
      }
    } catch (err) {
      // Draft is kept so the user can retry.
      if (!ctrl.signal.aborted) setSubmitError(err instanceof Error ? err.message : String(err));
    } finally {
      if (!ctrl.signal.aborted) setSubmitting(false);
    }
  };

  const runAction = async (action: AssistantAction) => {
    if (!viewKey) {
      setSubmitError("Sign in again before running this action.");
      return;
    }
    setActionBusy(true);
    setSubmitError(null);
    const ctrl = new AbortController();
    mutateAbort.current = ctrl;
    const forKey = viewKey;
    try {
      const res = await fetch(`${base}/actions/${encodeURIComponent(action.id)}`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(
          action.kind === "recover_catalogue"
            ? { confirm: true, courseUrls: recoverCandidates(action).slice(0, RECOVER_MAX).map(c => c.url) }
            : action.kind === "confirm_held"
              ? { confirm: true, courseIds: selectedConfirmIds(action) }
              : { confirm: true },
        ),
        signal: ctrl.signal,
      });
      if (!res.ok) throw new Error(await errorFor(res));
      const t = await readResponseJson<AssistantThread>(res);
      if (!t) throw new Error("Assistant returned an empty response.");
      accept(forKey, t);
    } catch (err) {
      if (!ctrl.signal.aborted) setSubmitError(err instanceof Error ? err.message : String(err));
    } finally {
      if (!ctrl.signal.aborted) { setActionBusy(false); setConfirming(null); }
    }
  };

  const queued = parseTime(thread?.queuedAt);
  const started = parseTime(thread?.startedAt);
  let elapsed = "";
  if (active && thread?.status === "queued" && queued !== null) elapsed = `Waiting ${formatDuration(Math.max(0, now - queued))}`;
  else if (active && started !== null) elapsed = `Researching ${formatDuration(Math.max(0, now - started))}`;
  const runningEvent = [...liveEvents].reverse().find(a => a.status === "running");
  const statusLine = runningEvent ? runningEvent.label
    : thread?.status === "queued" ? "Queued, waiting for a research slot"
    : (thread?.phase || "Working");
  const related = onReviewJob ? relatedReviewsFor(thread, jobId) : [];
  const hasConversation = !!(thread?.messages.length || history.messages.length || liveEvents.length || active);
  const timeline = buildTimeline(history.messages, thread?.messages ?? []);
  const universityName = thread?.universityName || history.universityName;

  const renderActions = (m: AssistantMessage) => !!m.actions?.length && (
    <div className="mt-3 space-y-2">
      {m.actions.map(a => (
        <div key={a.id} className="rounded-xl border border-amber-200 bg-amber-50/80 p-3" data-testid={`assistant-action-${a.id}`}>
          {a.state !== "superseded" && <>
          {a.intakeConsolidation && <AssistantIntakeConsolidation preview={a.intakeConsolidation} />}
          {a.intakeConsolidations?.map(preview => <AssistantIntakeConsolidation key={preview.keepId} preview={preview} />)}
          {a.blockedIntakeConsolidations?.length ? <details>
            <summary>{a.blockedIntakeConsolidations.length} intake families need review</summary>
            {a.blockedIntakeConsolidations.map(preview => <AssistantIntakeConsolidation key={preview.keepId} preview={preview} />)}
          </details> : null}
          </>}
          <div className="flex items-center gap-2 text-[13px]">
            <Wrench className="h-3.5 w-3.5 text-amber-700" aria-hidden />
            <span className="flex-1 font-medium text-amber-950">{a.label}</span>
            <span className="rounded-full bg-amber-100 px-2 py-0.5 font-mono text-[10.5px] text-amber-900" data-testid={`status-action-${a.id}`}>{a.state === "needs_review" ? "Needs review" : a.state}</span>
          </div>
          <p className="mt-1 text-[12px] text-amber-900">
            {a.courseCount} {a.kind === "merge_intakes" || a.kind === "undo_intake_merge"
              ? `intake record${a.courseCount === 1 ? "" : "s"}`
              : `course${a.courseCount === 1 ? "" : "s"}`}{a.fields.length ? ` · ${a.fields.map(fieldLabel).join(", ")}` : ""}
          </p>
          {a.courseScope && <AssistantRepairPreview scope={a.courseScope}
            previews={a.repairPreview} testId={`repair-preview-${a.id}`} scrollable={false}
            applied={a.state === "completed" && typeof a.valuesChanged === "number"} />}
          {a.nameCleanup && <details className="mt-2 text-xs text-amber-950">
            <summary>Course names to clean ({a.nameCleanup.length})</summary>
            <p>Names only. Intakes, fees and delivery options are retained; no records are merged.</p>
            <ul className="mt-1 space-y-1">
              {a.nameCleanup.map((item, index) => <li key={index}>
                {item.beforeName} → {item.afterName} · Intakes: {item.intakes.join(", ")}
              </li>)}
            </ul>
          </details>}
          {(a.state === "starting" || a.state === "running") && (
            <div className="mt-2 flex items-center gap-2">
              {a.progress && (
                <div className="flex-1 min-w-0">
                  <div className="h-1.5 overflow-hidden rounded-full bg-amber-100" role="progressbar" aria-valuemin={0} aria-valuemax={a.progress.total} aria-valuenow={a.progress.current}>
                    <div className="h-full origin-left bg-amber-500 motion-safe:transition-transform" style={{ transform: `scaleX(${a.progress.total ? a.progress.current / a.progress.total : 0})` }} />
                  </div>
                  <p className="mt-1 font-mono text-[11px] text-amber-800">{a.progress.current}/{a.progress.total} · {a.progress.status}</p>
                  {a.progress.stalled && (
                    <p role="alert" className="mt-1 text-[11.5px] font-medium text-red-700" data-testid={`stalled-warning-${a.id}`}>
                      {a.progress.stalledWarning || "Job appears stalled — waiting for worker auto-resume."}
                    </p>
                  )}
                </div>
              )}
              <Button
                size="sm"
                variant="destructive"
                className="h-7 shrink-0 px-2.5 text-[11.5px]"
                disabled={actionBusy}
                data-testid={`button-stop-action-${a.id}`}
                onClick={async () => {
                  if (!viewKey) return;
                  const forKey = viewKey;
                  setActionBusy(true);
                  setSubmitError(null);
                  try {
                    const res = await fetch(`${base}/actions/${encodeURIComponent(a.id)}/stop`, {
                      method: "POST",
                      credentials: "include",
                    });
                    if (!res.ok) throw new Error(await errorFor(res));
                    const next = await readResponseJson<AssistantThread>(res);
                    if (next) accept(forKey, next);
                    onChanged?.();
                  } catch (err) {
                    setSubmitError(err instanceof Error ? err.message : String(err));
                  } finally {
                    setActionBusy(false);
                  }
                }}
              >
                Stop
              </Button>
            </div>
          )}
          {a.state === "error" && (
            <p role="alert" className="mt-1.5 text-[12px] text-red-700">
              {a.error || "Action failed."}{a.jobId && !a.courseResults && (a.kind !== "repair_catalogue" || a.jobId !== jobId) ? " Some courses may already have been updated; review data was refreshed." : ""}
            </p>
          )}
          {a.state === "completed" && <p className="mt-1.5 text-[12px] text-green-800">{a.resultSummary || "Job finished. Updated pending data was refreshed. Nothing was published."}</p>}
          {a.state === "superseded" && <p className="mt-1.5 text-[12px] text-slate-600">{a.resultSummary || "This preview is outdated and cannot be run again."}</p>}
          {a.state === "needs_review" && <p role="status" className="mt-1.5 text-[12px] text-amber-900">
            {a.resultSummary || "Partial recovery completed. Quality checks still require review; nothing was published."}
          </p>}
          {!!a.courseResults?.length && (
            <ul className="mt-2 space-y-2 text-[12px] text-amber-950" data-testid={`course-results-${a.id}`}>
              {a.courseResults.map(result => (
                <li key={result.id ?? result.url}>
                  <span className="block break-all font-medium">{result.url}</span>
                  <span>{result.message}</span>
                </li>
              ))}
            </ul>
          )}
          {(["completed", "error", "needs_review"].includes(a.state)) && a.jobId && onReviewJob && (a.kind !== "repair_catalogue" || a.jobId !== jobId) && (
            <Button size="sm" variant="outline" className="mt-2 h-8 text-[12px]"
              onClick={() => onReviewJob(a.jobId!)} data-testid={`button-open-review-${a.id}`}>
              <ExternalLink className="mr-1 h-3 w-3" aria-hidden />
              {a.kind === "repair_catalogue" ? "Open verification review" : "Open course review"}
            </Button>
          )}
          <details className="group mt-2" data-testid={`details-operation-${a.id}`}>
            <summary className="cursor-pointer select-none text-[11.5px] font-medium text-amber-900 hover:text-amber-950 focus-visible:outline focus-visible:outline-2 focus-visible:outline-teal-600">Operation details</summary>
            <div className="mt-1.5"><CodeBlock code={operationDetailsJson(a)} lang="json" testId={`code-operation-${a.id}`} /></div>
          </details>
          {a.state === "proposed" && a.automaticPending && (
            <p className="mt-2 text-[12px] text-teal-800" role="status">Starting automatically. Results will appear here; nothing will be published.</p>
          )}
          {a.kind === "confirm_held" && !!a.confirmCandidates?.length && a.state === "proposed" && (() => {
            const chosen = new Set(selectedConfirmIds(a));
            return (
              <div className="mt-2 space-y-1.5" data-testid={`confirm-held-list-${a.id}`}>
                <div className="flex items-center justify-between text-[11.5px] text-amber-950">
                  <span className="font-medium">
                    Verified courses awaiting staff confirmation ({chosen.size} / {a.confirmCandidates.length} selected)
                  </span>
                  <div className="flex gap-2">
                    <button type="button" className="underline hover:text-teal-800" onClick={() => setAllConfirmIds(a, true)}>Select all</button>
                    <button type="button" className="underline hover:text-teal-800" onClick={() => setAllConfirmIds(a, false)}>Clear</button>
                  </div>
                </div>
                <div className="max-h-72 overflow-auto rounded-md border border-amber-200 bg-white">
                  <table className="w-full text-left text-[11.5px]">
                    <thead className="sticky top-0 border-b bg-amber-50/95 text-slate-700">
                      <tr>
                        <th className="w-6 px-2 py-1"></th>
                        <th className="px-2 py-1">Course</th>
                        <th className="px-2 py-1">Fee / Year</th>
                        <th className="px-2 py-1">IELTS</th>
                        <th className="px-2 py-1">Duration</th>
                        <th className="px-2 py-1">Location</th>
                      </tr>
                    </thead>
                    <tbody>
                      {a.confirmCandidates.map(c => {
                        const evHref = safeSourceUrl(c.evidenceUrl || c.url);
                        const feeTxt = c.fee !== null ? `${c.currency ? `${c.currency} ` : ""}${c.fee.toLocaleString()}${c.feeYear ? ` (${c.feeYear})` : ""}` : "—";
                        const ieltsTxt = c.ielts !== null ? `${c.ielts.toFixed(1)}${c.ieltsMin !== null ? ` (min ${c.ieltsMin.toFixed(1)})` : ""}` : "—";
                        return (
                          <tr key={c.id} className="border-b last:border-0 hover:bg-amber-50/40">
                            <td className="px-2 py-1 align-top">
                              <input
                                type="checkbox"
                                checked={chosen.has(c.id)}
                                onChange={() => toggleConfirmId(a, c.id)}
                                aria-label={`Select ${c.name}`}
                              />
                            </td>
                            <td className="px-2 py-1 align-top">
                              <div className="font-medium text-slate-900">{c.name}</div>
                              {evHref && (
                                <a href={evHref} target="_blank" rel="noopener noreferrer nofollow" className="text-[10.5px] text-teal-800 underline">
                                  Evidence
                                </a>
                              )}
                            </td>
                            <td className="whitespace-nowrap px-2 py-1 align-top text-slate-700">{feeTxt}</td>
                            <td className="whitespace-nowrap px-2 py-1 align-top text-slate-700">{ieltsTxt}</td>
                            <td className="whitespace-nowrap px-2 py-1 align-top text-slate-700">{c.duration || "—"}</td>
                            <td className="px-2 py-1 align-top text-slate-700">{c.location || "—"}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            );
          })()}
          {a.state === "proposed" && !a.automaticPending && (
            <div className="mt-2 space-y-2">
              <Button type="button" size="sm" variant="outline" className="h-8 border-amber-300 text-[12px]"
                disabled={disabled || actionBusy || (isImport(a) && importsBlocked) || (a.kind === "confirm_held" && selectedConfirmIds(a).length === 0)}
                onClick={() => actionNeedsConfirmation(a) ? openConfirm(a) : void runAction(a)} data-testid={`button-run-action-${a.id}`}>
                {actionBusy && confirming?.id === a.id && <Loader2 className="mr-1 h-3 w-3 motion-safe:animate-spin" aria-hidden />}
                {isImport(a) && importsBlocked ? "Imports paused or status unavailable"
                  : a.kind === "confirm_held" ? `Confirm selected (${selectedConfirmIds(a).length})`
                  : a.kind === "undo_staff_location" ? "Undo locations" : "Run now"}
              </Button>
              {confirming?.id === a.id && (
                <div className="flex flex-wrap items-center gap-2 rounded-lg border border-amber-300 bg-white px-2.5 py-2 text-[12px] text-amber-950" data-testid={`inline-confirm-${a.id}`}>
                  <span className="flex-1">Confirm running &ldquo;{a.label}&rdquo; ({a.courseCount} course{a.courseCount === 1 ? "" : "s"}, review only — nothing published)?</span>
                  <Button type="button" size="sm" className="h-7 text-[11.5px]" disabled={actionBusy}
                    onClick={() => void runAction(a)} data-testid={`button-inline-confirm-${a.id}`}>
                    {actionBusy && <Loader2 className="mr-1 h-3 w-3 motion-safe:animate-spin" aria-hidden />}
                    Confirm and start
                  </Button>
                  <Button type="button" size="sm" variant="ghost" className="h-7 text-[11.5px]" disabled={actionBusy}
                    onClick={() => setConfirming(null)}>
                    Cancel
                  </Button>
                </div>
              )}
              {submitError && (
                <p role="alert" className="text-[12px] text-red-700">{submitError}</p>
              )}
            </div>
          )}
        </div>
      ))}
    </div>
  );

  return (
    <section
      className="flex h-[min(82dvh,820px)] min-h-[440px] flex-col overflow-hidden rounded-2xl border border-slate-200 bg-[#f6f4ee] shadow-[0_1px_0_rgba(15,23,42,0.04),0_8px_24px_-12px_rgba(15,60,60,0.18)]"
      aria-label="Scrape assistant"
      data-testid="scrape-prompt-assistant"
    >
      <header className="flex shrink-0 items-center gap-2.5 border-b border-slate-200/80 bg-[#fbfaf6] px-4 py-3">
        <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-teal-800 text-teal-50" aria-hidden>
          <Sparkles className="h-3.5 w-3.5" />
        </span>
        <div className="min-w-0">
          <h3 className="truncate text-[14px] font-semibold leading-tight text-slate-900" data-testid="text-assistant-title">{universityName || "Scrape assistant"}</h3>
          <p className="truncate text-[11.5px] text-slate-500">{universityName ? "Scrape assistant · " : ""}Researches and repairs pending records. Never publishes automatically.</p>
        </div>
        {thread?.reviewCounts && (() => {
          const rc = thread.reviewCounts;
          const same = rc.providerPendingRows === rc.thisJobPendingRows;
          return (
            <span className={`ml-auto inline-flex max-w-[45%] shrink-0 truncate rounded-full border border-teal-200 bg-teal-50 px-2.5 py-1 text-[11px] text-teal-900`}
              title={`${rc.providerPendingRows} pending rows across this university's reviews; ${rc.thisJobPendingRows} in this review`}
              data-testid="assistant-review-counts">
              {same ? `${rc.thisJobPendingRows} pending` : `${rc.thisJobPendingRows} pending here · ${rc.providerPendingRows} across university`}
            </span>
          );
        })()}
        {active && (
          <span className={`${thread?.reviewCounts ? "" : "ml-auto "}flex shrink-0 items-center gap-1.5 rounded-full bg-teal-100 px-2.5 py-1 text-[11.5px] font-medium text-teal-900`} data-testid="status-assistant-active">
            <Loader2 className="h-3 w-3 motion-safe:animate-spin" aria-hidden />
            {thread?.status === "queued" ? "Queued" : "Working"}
          </span>
        )}
      </header>
      {viewKey && (
        // Always mounted (it supplies import permission state); visually tucked away.
        <details className="group shrink-0 border-b border-slate-200/70 bg-[#fbfaf6] px-4 text-[11.5px] sm:px-6" data-testid="assistant-conversation-controls">
          <summary className="cursor-pointer select-none py-1.5 text-slate-500 hover:text-slate-800 focus-visible:outline focus-visible:outline-2 focus-visible:outline-teal-600">Conversation controls &amp; eligibility policy</summary>
          <div className="pb-2 space-y-2">
            <AssistantImportStatus key={viewKey} base={base} onStatus={updateImportStatus} />
            <AssistantPolicyControls key={`policy-${viewKey}`} />
          </div>
        </details>
      )}

      <div className="relative flex min-h-0 flex-1 flex-col">
        <div
          ref={scrollRef}
          onScroll={onScroll}
          className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-4 py-5 sm:px-6"
          style={{ overflowAnchor: "none" }}
          data-testid="assistant-scroll"
        >
          {loading && (
            <div className="space-y-3" aria-busy="true" data-testid="assistant-loading">
              <div className="ml-auto h-9 w-1/2 rounded-2xl bg-slate-200/70 motion-safe:animate-pulse" />
              <div className="h-3 w-2/3 rounded bg-slate-200/70 motion-safe:animate-pulse" />
              <div className="h-3 w-1/2 rounded bg-slate-200/70 motion-safe:animate-pulse" />
            </div>
          )}

          {loadError && (
            <div role="alert" className="mb-4 flex items-start gap-2 rounded-xl border border-red-200 bg-red-50 p-3 text-[13px] text-red-800" data-testid="assistant-load-error">
              <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
              <span className="flex-1">{loadError}</span>
              <Button size="sm" variant="outline" className="h-7 text-[12px]" onClick={() => setReloadKey(k => k + 1)} data-testid="button-assistant-retry">
                Retry
              </Button>
            </div>
          )}

          {(thread || history.messages.length > 0) && (history.loading || history.error || (history.loaded && history.hasMore) || (history.loaded && history.messages.length > 0)) && (
            <div className="mb-4 flex justify-center" data-testid="assistant-history-edge">
              {history.loading ? (
                <div className="w-full space-y-2" aria-busy="true" role="status" aria-label="Loading earlier messages" data-testid="assistant-history-loading">
                  <div className="ml-auto h-8 w-2/5 rounded-2xl bg-slate-200/60 motion-safe:animate-pulse" />
                  <div className="h-3 w-3/5 rounded bg-slate-200/60 motion-safe:animate-pulse" />
                </div>
              ) : history.error ? (
                <div role="alert" className="flex items-center gap-2 rounded-full border border-red-200 bg-red-50 py-1 pl-3 pr-1 text-[12px] text-red-800" data-testid="assistant-history-error">
                  <span>Earlier messages could not load.</span>
                  <button type="button" onClick={history.retry}
                    className="inline-flex items-center gap-1 rounded-full bg-white px-2.5 py-0.5 font-medium text-red-800 hover:bg-red-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-teal-600"
                    data-testid="button-history-retry">
                    <RotateCw className="h-3 w-3" aria-hidden /> Retry
                  </button>
                </div>
              ) : history.hasMore ? (
                <button type="button" onClick={history.loadOlder}
                  className="rounded-full px-3 py-1 text-[11.5px] text-teal-800 hover:bg-teal-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-teal-600"
                  data-testid="button-history-older">Show earlier messages</button>
              ) : (
                <p className="text-[11px] text-slate-400" data-testid="text-history-start">Start of your conversation{universityName ? ` about ${universityName}` : ""}</p>
              )}
            </div>
          )}
          {thread && !hasConversation && (
            <div className="mx-auto max-w-lg py-4 text-center" data-testid="assistant-empty">
              <p className="text-[15px] font-semibold text-slate-900">What should I look into?</p>
              <p className="mt-1 text-[12.5px] text-slate-600">
                Name an existing course to edit its fields without creating another course. Location values you supply are saved as staff-provided, not as verified website facts. “Add this in all courses” repeats the last location edit across this provider without discovery. Published records and changes over 10 rows require confirmation.
              </p>
              <div className="mt-4 flex flex-col gap-2 text-left">
                {EXAMPLES.map((ex, i) => (
                  <button key={i} type="button" disabled={disabled}
                    onClick={() => { setPrompt(ex); inputRef.current?.focus(); }}
                    className="rounded-xl border border-slate-200 bg-white px-3 py-2 text-[12.5px] text-slate-700 hover:border-teal-300 hover:bg-teal-50/60 focus-visible:outline focus-visible:outline-2 focus-visible:outline-teal-600 disabled:opacity-50 motion-safe:transition-colors"
                    data-testid={`button-example-${i}`}>
                    {ex}
                  </button>
                ))}
              </div>
            </div>
          )}

          {hasConversation && (
            <ol className="space-y-5" data-testid="assistant-history">
              {timeline.map((entry, ti) => {
                const day = dayLabel(entry.at);
                const prevDay = ti > 0 ? dayLabel(timeline[ti - 1].at) : null;
                const divider = day && day !== prevDay && (
                  <li className="flex items-center gap-3 py-1 text-[11px] text-slate-400" aria-hidden data-testid="assistant-day-divider">
                    <span className="h-px flex-1 bg-slate-200" />{day}<span className="h-px flex-1 bg-slate-200" />
                  </li>
                );
                if (entry.kind === "saved") return (
                  <Fragment key={entry.key}>
                    {divider}
                    <AssistantSavedMessage message={entry.message} at={entry.at} currentJobId={jobId} onReviewJob={onReviewJob} />
                  </Fragment>
                );
                const m = entry.message;
                const i = entry.liveIndex;
                const time = clockTime(entry.at);
                const archived = m.role === "assistant" ? validEvents(m.activity) : [];
                const archivedFailed = archived.some(a => a.status === "error");
                return (
                  <Fragment key={entry.key}>
                    {divider}
                    {archived.length > 0 && (
                      <li className="pl-10" data-testid={`assistant-turn-activity-${i}`}>
                        <details className="group" open={archivedFailed || undefined}>
                          <summary className={`inline-flex cursor-pointer select-none items-center gap-1.5 rounded-full px-2 py-0.5 text-[11.5px] hover:bg-black/[0.04] focus-visible:outline focus-visible:outline-2 focus-visible:outline-teal-600 ${archivedFailed ? "text-red-700" : "text-slate-500"}`}>
                            <Wrench className="h-3 w-3" aria-hidden />
                            {archived.length} research step{archived.length === 1 ? "" : "s"}{archivedFailed ? ", some failed" : ""}
                          </summary>
                          <div className="mt-2"><EventList events={archived} testId={`list-activity-${i}`} /></div>
                        </details>
                      </li>
                    )}
                    {m.role === "user" ? (
                      <li className="flex flex-col items-end" data-testid={`assistant-message-${i}`} data-role="user">
                        <div className="max-w-[85%] rounded-2xl rounded-br-md bg-[#e6ece9] px-3.5 py-2.5 text-[13.5px] leading-relaxed text-slate-900">
                          <span className="sr-only">You said: </span>
                          {m.attachments?.length && m.turnId ? (
                            <AssistantMessageAttachments jobId={m.jobId || jobId} turnId={m.turnId} attachments={m.attachments} />
                          ) : m.attachment && m.turnId && ["image/png", "image/jpeg"].includes(m.attachment.contentType) && (
                            <AssistantMessageAttachment
                              src={`${base}/messages/${encodeURIComponent(m.turnId)}/image`}
                              filename={m.attachment.filename} />
                          )}
                          <p className="whitespace-pre-wrap break-words">{String(m.content ?? "")}</p>
                        </div>
                        {time && <time dateTime={m.createdAt} className="mt-1 pr-1 text-[10.5px] text-slate-400">{time}</time>}
                      </li>
                    ) : (
                      <li className="flex gap-3" data-testid={`assistant-message-${i}`} data-role="assistant">
                        <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-teal-800 text-teal-50" aria-hidden>
                          <GraduationCap className="h-3.5 w-3.5" />
                        </span>
                        <div className="min-w-0 flex-1 text-[13.5px] text-slate-800">
                          <span className="sr-only">Assistant: </span>
                          {/* Safe markdown: rendered as React text nodes, never as HTML. */}
                          <AssistantMarkdown content={String(m.content ?? "")} />
                          {!!m.sources?.length && (
                            <details className="mt-2.5">
                              <summary className="cursor-pointer select-none text-[12px] text-teal-800 hover:text-teal-950 focus-visible:outline focus-visible:outline-2 focus-visible:outline-teal-600">Evidence ({m.sources.length})</summary>
                              <div className="mt-1.5 space-y-2">
                              {m.sources.map((s, si) => {
                                const sourceHref = safeSourceUrl(s.url);
                                const page = typeof s.page === "number" && Number.isSafeInteger(s.page) && s.page > 0 ? s.page : null;
                                const href = sourceHref && page ? `${sourceHref.split("#")[0]}#page=${page}` : sourceHref;
                                return (
                                  <blockquote key={si} className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-[12.5px]">
                                    {href ? (
                                      <a href={href} target="_blank" rel="noopener noreferrer nofollow" className="inline-flex items-center gap-1 font-medium text-teal-800 underline underline-offset-2" data-testid={`link-source-${i}-${si}`}>
                                        {s.title || sourceHref}{page && <span> · Page {page}</span>} <ExternalLink className="h-3 w-3" aria-hidden />
                                      </a>
                                    ) : (
                                      <span className="text-slate-700">{s.title}{page && ` · Page ${page}`} (link unavailable)</span>
                                    )}
                                    {s.excerpt && <p className={page
                                      ? "mt-1 overflow-x-auto whitespace-pre font-mono text-slate-600"
                                      : "mt-1 italic text-slate-600"}>{page ? s.excerpt : `"${s.excerpt}"`}</p>}
                                  </blockquote>
                                );
                              })}
                              </div>
                            </details>
                          )}
                          {m.comparison && typeof m.comparison === "object" && (
                            <CatalogueComparisonView comparison={m.comparison} onReviewJob={onReviewJob} testId={`assistant-comparison-${i}`} />
                          )}
                          {m.documentReview && typeof m.documentReview === "object" && (
                            <DocumentReviewView review={m.documentReview} testId={`assistant-document-review-${i}`} />
                          )}
                          {m.documentReviews?.map((d, index) => <section key={index} className="mt-3">
                            <h4 className="mb-1 break-all text-sm font-semibold">{d.filename}</h4>
                            <DocumentReviewView review={d.review} testId={`assistant-document-review-${i}-${index}`} />
                          </section>)}
                          {renderActions(m)}
                          {m.codeRepair && <AssistantCodeRepair jobId={m.jobId ?? jobId} repairRef={m.codeRepair} />}
                          {time && <time dateTime={m.createdAt} className="mt-1 block text-[10.5px] text-slate-400">{time}</time>}
                        </div>
                      </li>
                    )}
                  </Fragment>
                );
              })}

              {liveEvents.length > 0 && (
                <li className="pl-1" data-testid="assistant-turn-activity-current">
                  <EventList events={liveEvents} testId="list-activity" />
                </li>
              )}

              {active && (
                <li className="flex items-center gap-2 pl-1 text-[12.5px] text-teal-900" data-testid="assistant-turn-working">
                  <Loader2 className="h-3.5 w-3.5 motion-safe:animate-spin" aria-hidden />
                  <span role="status" aria-live="polite" data-testid="text-activity-current">{statusLine}</span>
                  {elapsed && <span className="ml-auto font-mono text-[11.5px] tabular-nums text-slate-500" data-testid="text-activity-elapsed">{elapsed}</span>}
                </li>
              )}

              {thread?.status === "error" && thread.error && (
                <li role="alert" className="flex items-start gap-2 rounded-xl border border-red-200 bg-red-50 p-3 text-[13px] text-red-800" data-testid="assistant-thread-error">
                  <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
                  <span>Investigation failed: {thread.error}</span>
                </li>
              )}
            </ol>
          )}
        </div>

        {showJump && (
          <button type="button" onClick={jumpToLatest}
            className="absolute bottom-3 right-4 flex items-center gap-1 rounded-full border border-slate-200 bg-white px-3 py-1.5 text-[12px] font-medium text-slate-700 shadow-md hover:bg-slate-50 focus-visible:outline focus-visible:outline-2 focus-visible:outline-teal-600"
            data-testid="button-jump-latest">
            <ArrowDown className="h-3.5 w-3.5" aria-hidden /> Jump to latest
          </button>
        )}
      </div>

      {related.length > 0 && (
        <div className="mx-4 mb-3 shrink-0 space-y-2 rounded-xl border border-teal-200 bg-white p-3 sm:mx-6" data-testid="assistant-related-reviews">
          <p className="text-[12.5px] font-semibold text-teal-900">Available course review</p>
          <p className="text-[11.5px] text-slate-600">A pending review in another job of this university includes a course you asked about. Opening it does not change earlier results here.</p>
          {related.map(r => (
            <div key={r.jobId} className="flex items-center gap-2 text-[12.5px]" data-testid={`related-review-${r.jobId}`}>
              <span className="min-w-0 flex-1 break-words text-slate-800">{String(r.courseName || "Course")}</span>
              <span className="font-mono text-[11px] text-slate-500">{String(r.status ?? "")}</span>
              <Button size="sm" variant="outline" className="h-8 text-[12px]"
                onClick={() => onReviewJob!(r.jobId)} data-testid={`button-open-related-review-${r.jobId}`}>
                <ExternalLink className="mr-1 h-3 w-3" aria-hidden /> Open review
              </Button>
            </div>
          ))}
        </div>
      )}

      {thread && (
        <form onSubmit={e => { e.preventDefault(); void submit(); }} className="shrink-0 border-t border-slate-200/80 bg-[#fbfaf6] px-4 py-3 sm:px-6">
          <label htmlFor={`assistant-prompt-${jobId}`} className="sr-only">Message the scrape assistant</label>
          {attachments.map(a => <AssistantQueuedAttachment key={a.seq} attachment={a}
            remove={() => uploads.remove(a.seq)} disabled={submitting} />)}
          {uploads.error && <p role="alert" data-testid="assistant-attachment-error" className="mb-2 text-xs text-red-700">{uploads.error}</p>}
          <input ref={fileRef} type="file" multiple accept="application/pdf,image/png,image/jpeg,.pdf,.png,.jpg,.jpeg" className="hidden" data-testid="input-assistant-document"
            onChange={e => { uploads.add(Array.from(e.target.files ?? [])); e.target.value = ""; }} />
          <div className="relative">
          {mention && (
            <PromptSuggestionList items={suggestions} active={Math.min(mentionIndex, Math.max(suggestions.length - 1, 0))}
              onPick={pickSuggestion} onRemove={savedPrompts.remove} onHover={setMentionIndex} />
          )}
          <div className="flex items-end gap-2 rounded-2xl border border-slate-300 bg-white px-3 py-2 focus-within:border-teal-600 focus-within:ring-2 focus-within:ring-teal-600/20 motion-safe:transition-shadow">
            <textarea
              ref={inputRef}
              id={`assistant-prompt-${jobId}`}
              value={prompt}
              onChange={e => { setPrompt(e.target.value); updateMention(e.target.value, e.target.selectionStart ?? e.target.value.length); }}
              onClick={e => updateMention(e.currentTarget.value, e.currentTarget.selectionStart ?? 0)}
              onBlur={() => setMention(null)}
              onPaste={e => {
                if (disabled || submitting) return;
                const items = Array.from(e.clipboardData.items ?? []);
                const files = items.filter(item => item.kind === "file").map(item => item.getAsFile())
                  .filter((file): file is File => !!file);
                const images = (files.length ? files : Array.from(e.clipboardData.files ?? []))
                  .filter(file => file.type.startsWith("image/"));
                if (!images.length) return; // Keep ordinary text paste native.
                e.preventDefault();
                uploads.add(images.map((image, index) => {
                  const suffix = image.type === "image/png" ? ".png" : image.type === "image/jpeg" ? ".jpg" : "";
                  return suffix && !/\.(png|jpe?g)$/i.test(image.name)
                    ? new File([image], `pasted-image${index ? `-${index + 1}` : ""}${suffix}`, {type: image.type}) : image;
                }));
              }}
              onKeyDown={e => {
                if (mention) {
                  if (e.key === "Escape") { e.preventDefault(); setMention(null); return; }
                  if (suggestions.length && e.key === "ArrowDown") { e.preventDefault(); setMentionIndex(i => (i + 1) % suggestions.length); return; }
                  if (suggestions.length && e.key === "ArrowUp") { e.preventDefault(); setMentionIndex(i => (i - 1 + suggestions.length) % suggestions.length); return; }
                  if (suggestions.length && (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey))) {
                    e.preventDefault(); pickSuggestion(suggestions[Math.min(mentionIndex, suggestions.length - 1)].text); return;
                  }
                }
                if (e.key !== "Enter" || e.shiftKey) return;
                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                e.preventDefault();
                void submit();
              }}
              placeholder={active ? "Draft here…" : "Message…"}
              rows={1}
              disabled={disabled}
              aria-describedby={`assistant-hint-${jobId}`}
              className="max-h-60 min-h-[24px] flex-1 resize-none bg-transparent py-1 text-[13.5px] leading-relaxed text-slate-900 placeholder:text-slate-400 focus:outline-none disabled:opacity-60"
              data-testid="input-assistant-prompt"
            />
            <Button type="button" size="icon" variant="ghost" aria-label="Save this prompt as a suggestion"
              title="Save prompt as a suggestion (type @ to use it)"
              className="h-8 w-8 shrink-0 rounded-full text-teal-800 hover:bg-teal-50"
              disabled={!prompt.trim()} onClick={saveCurrentPrompt} data-testid="button-save-prompt">
              {savedNotice?.startsWith("Prompt saved") ? <BookmarkCheck className="h-4 w-4" aria-hidden /> : <Bookmark className="h-4 w-4" aria-hidden />}
            </Button>
            <Button type="button" size="icon" variant="ghost" aria-label="Attach up to 5 PDFs or images (2 MB each)"
              className="h-8 w-8 shrink-0 rounded-full text-teal-800 hover:bg-teal-50"
              disabled={disabled || submitting} onClick={() => fileRef.current?.click()} data-testid="button-attach-document">
              <Paperclip className="h-4 w-4" aria-hidden />
            </Button>
            <Button type="submit" size="icon" aria-label={active ? "Assistant is working" : submitting ? "Sending" : "Send message"}
              className="h-8 w-8 shrink-0 rounded-full bg-teal-800 text-teal-50 hover:bg-teal-900 disabled:bg-slate-300"
              disabled={disabled || busy || !lengthOk || attachBlocks} data-testid="button-assistant-submit">
              {busy ? <Loader2 className="h-4 w-4 motion-safe:animate-spin" aria-hidden /> : <ArrowUp className="h-4 w-4" aria-hidden />}
            </Button>
          </div>
          </div>
          {savedNotice && <p role="status" className="mt-1 text-[11.5px] text-teal-800" data-testid="text-saved-prompt-notice">{savedNotice}</p>}
          <p id={`assistant-hint-${jobId}`} className="mt-1.5 text-[11px] text-slate-500">Type @ for prompt suggestions. Enter to send, Shift+Enter for a new line. Paste images or attach up to 5 PDF, PNG or JPEG files, 2 MB each.</p>
          {submitError && (
            <p role="alert" className="mt-1 text-[12px] text-red-700" data-testid="assistant-submit-error">{submitError}</p>
          )}
        </form>
      )}

      <AlertDialog open={!!confirming} onOpenChange={open => { if (!open && !actionBusy) setConfirming(null); }}>
        <AlertDialogContent data-testid="dialog-confirm-action"
          className="flex max-h-[calc(100dvh-2rem)] w-[calc(100vw-2rem)] max-w-3xl flex-col overflow-hidden">
          <AlertDialogHeader className="min-h-0 overflow-y-auto overscroll-contain pr-1">
            <AlertDialogTitle className="flex items-center gap-2">
              <ShieldAlert className="h-4 w-4 text-amber-600" aria-hidden /> Run "{confirming?.label}"?
            </AlertDialogTitle>
            <AlertDialogDescription asChild>
              <div className="space-y-2 text-sm">
                <p>
                  {confirming?.kind === "runtime_tuning"
                    ? "This requests the displayed old/new settings for this job only. The owning worker must acknowledge before this is reported as applied. Active requests finish normally. Provider throttles and fleet limits remain in place. Nothing is restarted, discarded or published."
                    : confirming?.kind === "undo_staff_location"
                    ? "This restores the prior audited locations and provenance. It refuses to overwrite later edits. No page fetch or discovery runs."
                    : confirming?.kind === "cleanup_names"
                    ? "This removes only the intake-date suffix from the listed pending course names. Intakes, fees, delivery options and source evidence are retained. No records are merged, excluded or published. Audited undo is available."
                    : confirming?.kind === "undo_name_cleanup"
                    ? "This restores the original course names only. It refuses to overwrite later edits and does not fetch pages or change intake or fee values."
                    : confirming?.kind === "staff_location" || confirming?.kind === "staff_edit"
                    ? "This saves the supplied values on the exact records listed in the chat, with staff-provided provenance and an audit log. It does not independently verify them, fetch pages or run catalogue discovery."
                    : confirming?.kind === "merge_intakes"
                    ? "This consolidates the listed intake-specific pending records into one course, removes the date suffix from its name, combines its existing intakes and softly excludes the duplicate rows. Conflicting values block the operation. Original source evidence is retained and an audited undo is provided. No discovery or fee re-extraction runs."
                    : confirming?.kind === "undo_intake_merge"
                    ? "This restores the exact records from the audited intake consolidation. It refuses to overwrite later edits. Nothing is fetched, approved or published."
                    : confirming?.kind === "repair_catalogue"
                    ? "This starts a bounded scraper repair for this job's catalogue."
                    : confirming?.kind === "recover_catalogue"
                    ? "This checks the selected not-recorded catalogue links and scrapes any that pass the usual eligibility checks into review data. Some may turn out not to be eligible courses."
                    : confirming?.kind === "scan_catalogue"
                    ? "This runs the existing configured full catalogue discovery for this university, bypassing cached pages, as a review-only run. It does not delete existing review rows. It may take considerably longer than the quick check. It cannot guarantee that every course on the website is discoverable, and it does not approve, delete or publish anything."
                    : confirming?.kind === "recheck_held"
                    ? "This runs the live verifier across all held (needs_confirmation) courses for this university, promotes every course that passes verification to pending, and reports the before/after hold-reason breakdown. Nothing is approved or published."
                    : confirming?.kind === "confirm_held"
                    ? `This confirms the ${confirming ? selectedConfirmIds(confirming).length : 0} selected verified course(s) awaiting staff confirmation and moves them to pending review. Nothing is approved or published.`
                    : confirming?.kind === "normalize_review"
                    ? "This applies generic review-quality normalisations (dual-award duration/degree, older-term dedupe, multi-campus locations, category reclassification, £0 -> TBC, deposit cleanup, acronym casing) to unapproved review rows only. Nothing is approved or published."
                    : confirming?.kind === "review_courses"
                    ? "This fetches the requested official course URLs into a fresh pending review. It does not rename the course in the current review or duplicate a published course."
                    : confirming?.kind === "document_update"
                    ? "This applies the document-sourced before/after values listed in the chat to the matched records. Each value cites the quoted PDF page."
                    : confirming?.kind === "retry_failed"
                      ? "This retries only the selected, settled failures. Attempt limits and backoff are listed in the chat. Successful URLs are not replayed."
                    : "This re-extracts the listed fields for staged review courses."}
                  {confirming?.kind === "runtime_tuning" ? ""
                    : confirming?.kind === "merge_intakes" || confirming?.kind === "undo_intake_merge" ? ` It affects ${confirming.courseCount} existing intake records, not different awards.`
                    : confirming?.kind === "staff_location" || confirming?.kind === "undo_staff_location" || confirming?.kind === "staff_edit" || confirming?.kind === "document_update" ? ` It changes ${confirming.courseCount} listed records, including ${confirming.publishedCount ?? 0} published records.`
                    : confirming?.kind === "scan_catalogue" ? " Results land in review data only."
                    : confirming?.kind === "recover_catalogue" ? ` It checks ${selectedUrls.length} selected link${selectedUrls.length === 1 ? "" : "s"}; results land in review data only.`
                    : ` It affects ${confirming?.courseCount} course${confirming?.courseCount === 1 ? "" : "s"} in review data only.`}
                </p>
                {confirming?.kind === "recover_catalogue" && (
                  <fieldset className="space-y-1.5" data-testid="fieldset-recover-courses">
                    <legend className="text-[12.5px] font-medium text-slate-800">
                      Not recorded candidates: select up to {RECOVER_MAX} <span className="font-mono" data-testid="text-recover-count">({selectedUrls.length}/{Math.min(RECOVER_MAX, recoverCandidates(confirming).length)} selected)</span>
                    </legend>
                    {recoverCandidates(confirming).length === 0 && <p className="text-[12px] text-red-700">No candidate links were supplied.</p>}
                    <div className="max-h-56 space-y-1 overflow-y-auto rounded-md border border-slate-200 p-2">
                      {recoverCandidates(confirming).map((c, ci) => {
                        const checked = selectedUrls.includes(c.url);
                        const href = safeSourceUrl(c.url);
                        return (
                          <label key={c.url} className="flex items-start gap-2 text-[12.5px]">
                            <input type="checkbox" className="mt-0.5 accent-teal-700" checked={checked}
                              disabled={actionBusy || (!checked && selectedUrls.length >= RECOVER_MAX)}
                              onChange={() => toggleUrl(c.url)} data-testid={`checkbox-recover-${ci}`} />
                            <span className="min-w-0">
                              <span className="block text-slate-800">{String(c.title || c.url)}</span>
                              <span className="block truncate font-mono text-[11px] text-slate-500">{href ?? "(link unavailable)"}</span>
                            </span>
                          </label>
                        );
                      })}
                    </div>
                    {selectedUrls.length === 0 && recoverCandidates(confirming).length > 0 && <p className="text-[12px] text-red-700" data-testid="text-recover-empty">Select at least one course.</p>}
                  </fieldset>
                )}
                {!!confirming?.fields.length && <p>Fields: {confirming.fields.map(fieldLabel).join(", ")}</p>}
                {confirming?.intakeConsolidation && <AssistantIntakeConsolidation preview={confirming.intakeConsolidation} />}
                {confirming?.intakeConsolidations?.map(preview => <AssistantIntakeConsolidation key={preview.keepId} preview={preview} />)}
                {confirming?.courseScope && <AssistantRepairPreview scope={confirming.courseScope}
                  previews={confirming.repairPreview} testId="confirmation-repair-preview" />}
                <p>It does not approve or publish any course. Results are not guaranteed to be accurate; review every changed value and its source afterwards.</p>
              </div>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter className="shrink-0">
            <AlertDialogCancel disabled={actionBusy} data-testid="button-cancel-action">Cancel</AlertDialogCancel>
            <AlertDialogAction
              disabled={actionBusy || (confirming?.kind === "recover_catalogue" && (selectedUrls.length < 1 || selectedUrls.length > RECOVER_MAX))}
              onClick={e => { e.preventDefault(); if (confirming) void runAction(confirming); }}
              data-testid="button-confirm-action"
            >
              {actionBusy && <Loader2 className="mr-1 h-3 w-3 motion-safe:animate-spin" aria-hidden />}
              {confirming?.kind === "recover_catalogue" ? "Check selected courses" : "Confirm and start"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </section>
  );
}
