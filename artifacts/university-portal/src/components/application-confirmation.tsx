import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { QueryClient, QueryClientContext, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import {
  getListApplicationReviewQueryKey,
  useConfirmApplication,
  useListApplicationReview,
  useListUniversities,
  useRecheckApplication,
} from "@workspace/api-client-react";
import type { ApplicationRecheck, ApplicationReviewRow } from "@workspace/api-client-react";
import { AlertTriangle, Bot, Check, ChevronDown, ChevronRight, ChevronsUpDown, Loader2, RefreshCw, Search, ShieldCheck, X } from "lucide-react";
import { Can } from "@/components/can";
import { ScrapePromptAssistant } from "@/components/scrape-prompt-assistant";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";

const PAGE_SIZE = 20;
const POLL_MS = 30_000;
const MAX_POLLS = 10;

const REASONS: Record<string, string> = {
  current_source_unconfirmed: "The current official course page has not been confirmed",
  eligibility_unconfirmed: "International eligibility has not been confirmed",
  course_name_unconfirmed: "The exact current course name has not been confirmed",
  campus_unconfirmed: "The current offering's campus has not been confirmed",
  intake_unconfirmed: "The current offering's intake months have not been confirmed",
  fee_unconfirmed: "Tuition for this full-time on-campus option has not been confirmed",
  english_unconfirmed: "This offering's English requirement has not been confirmed",
  duration_unconfirmed: "This offering's duration has not been confirmed",
  part_time_only: "Only part-time study is available",
  online_only: "Only online or distance study is available",
  domestic_only: "The course is only available to home or domestic students",
  no_full_time_on_campus_option: "No eligible full-time on-campus option has been confirmed",
  archived_page: "The source is an archived page",
  year_suffixed_source: "An older year-suffixed URL needs a verified current course page",
  conflicting_sources: "Sources or study options conflict; no combined value was chosen",
  staff_confirmation_required: "Complete source evidence still needs explicit staff confirmation",
  offering_changed_since_verification: "Offering values changed after their source verification",
  offering_values_unconfirmed: "Stored study-option values do not match the verified option",
  not_selected_for_verification: "This catalogue URL was not selected for verification",
  missing_fee: "Tuition fee not found on the official page",
  missing_intake: "Intake dates not found on the official page",
  missing_english: "English requirement not found",
  missing_duration: "Course duration not found",
  missing_url: "No official course URL recorded",
  source_conflict: "Official sources disagree; no value was chosen",
  conflicting_candidates: "Multiple candidate values conflict",
  source_unreachable: "Official source could not be read",
  not_current: "Source page is not the current official page",
  not_offered: "Course appears not to be offered for application",
  ineligible: "Offering is not eligible for student applications",
  catalogue_unmatched: "Catalogue entry has no matching course page",
};

export function readableReason(code: string): string {
  if (REASONS[code]) return REASONS[code];
  const t = code.replace(/[_.-]+/g, " ").trim();
  return t ? t[0].toUpperCase() + t.slice(1) : code;
}

function asText(v: unknown): string {
  if (v === null || v === undefined) return "";
  if (typeof v === "string") return v;
  if (typeof v === "number" || typeof v === "boolean") return String(v);
  try { return JSON.stringify(v); } catch { return String(v); }
}

function safeHref(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    return u.protocol === "https:" || u.protocol === "http:" ? u.toString() : null;
  } catch { return null; }
}

function errorMessage(err: unknown): { message: string; unmet: string[] } {
  const e = err as { status?: number; data?: unknown; message?: string } | null;
  const data = (e?.data ?? {}) as Record<string, unknown>;
  const detail = data.detail as unknown;
  const unmetRaw = (data.unmet ?? data.reasonCodes ?? (detail as Record<string, unknown> | undefined)?.unmet
    ?? (detail as Record<string, unknown> | undefined)?.reasonCodes) as unknown;
  const unmet = Array.isArray(unmetRaw) ? unmetRaw.map(asText) : [];
  const message = typeof detail === "string" ? detail
    : typeof data.message === "string" ? data.message
    : e?.message ?? "Request failed";
  return { message, unmet };
}

function KV({ obj, testId }: { obj: Record<string, unknown>; testId: string }) {
  const entries = Object.entries(obj ?? {});
  if (!entries.length) return <p className="text-xs text-muted-foreground italic">None recorded</p>;
  return (
    <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-xs" data-testid={testId}>
      {entries.map(([k, v]) => (
        <div key={k} className="contents">
          <dt className="font-mono text-muted-foreground">{k}</dt>
          <dd className="whitespace-pre-wrap break-words">{asText(v)}</dd>
        </div>
      ))}
    </dl>
  );
}

interface RowProps {
  row: ApplicationReviewRow;
  index: number;
  universityId: number;
  onDone: (rowId: number, r: ApplicationRecheck, kind: "recheck" | "confirm") => void;
}

function ReviewRow({ row, index, universityId, onDone }: RowProps) {
  const [open, setOpen] = useState(false);
  const [feedback, setFeedback] = useState<{ tone: "ok" | "err"; text: string; unmet?: string[] } | null>(null);
  const recheck = useRecheckApplication({
    mutation: {
      onSuccess: (r) => {
        setFeedback({ tone: "ok", text: `Rechecked against the current official page. Status: ${r.status}, bucket: ${r.bucket}. Not published.` });
        onDone(r.rowId, r, "recheck");
      },
      onError: (err) => { const m = errorMessage(err); setFeedback({ tone: "err", text: m.message, unmet: m.unmet }); },
    },
  });
  const confirm = useConfirmApplication({
    mutation: {
      onSuccess: (r) => {
        setFeedback({ tone: "ok", text: `Released into normal review (bucket: ${r.bucket}). Not approved and not published.` });
        onDone(r.rowId, r, "confirm");
      },
      onError: (err) => {
        const m = errorMessage(err);
        const status = (err as { status?: number } | null)?.status;
        setFeedback({ tone: "err", text: status === 409 ? `Evidence insufficient. Hold kept. ${m.message}` : m.message, unmet: m.unmet });
      },
    },
  });
  const busy = recheck.isPending || confirm.isPending;
  const href = safeHref(row.url);
  const key = row.id ?? `ledger-${index}`;
  const excluded = row.status.toLowerCase().includes("exclu");

  return (
    <li className="border rounded-md bg-card" data-testid={`row-application-${key}`}>
      <button
        type="button"
        onClick={() => setOpen(o => !o)}
        className="w-full flex items-start gap-2 p-2.5 text-left hover:bg-muted/50"
        data-testid={`button-expand-application-${key}`}
      >
        {open ? <ChevronDown className="w-4 h-4 mt-0.5 shrink-0" /> : <ChevronRight className="w-4 h-4 mt-0.5 shrink-0" />}
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium truncate">{row.name ?? "Unnamed catalogue entry"}</span>
            <Badge variant="outline" className={excluded ? "border-red-200 text-red-700 bg-red-50" : "border-amber-200 text-amber-800 bg-amber-50"} data-testid={`status-application-${key}`}>
              {row.status}
            </Badge>
            {row.id === null && <Badge variant="outline" className="text-slate-600">Catalogue ledger</Badge>}
            {row.candidateEvidence.length > 1 && <Badge variant="outline" className="border-orange-200 text-orange-700">{row.candidateEvidence.length} conflicting candidates</Badge>}
          </div>
          <div className="mt-1 flex flex-wrap gap-1">
            {row.reasonCodes.map(c => (
              <span key={c} className="text-[11px] text-muted-foreground">{readableReason(c)} <code className="font-mono text-[10px] bg-muted px-1 rounded">{c}</code></span>
            ))}
          </div>
        </div>
      </button>
      {open && (
        <div className="border-t p-3 space-y-3 text-sm">
          <div>
            <p className="text-xs font-semibold text-muted-foreground uppercase tracking-wide mb-1">Source URL</p>
            {href ? <a href={href} target="_blank" rel="noopener noreferrer" className="text-xs text-blue-600 underline break-all" data-testid={`link-source-${key}`}>{href}</a>
              : <p className="text-xs text-muted-foreground italic">{row.url ? `Unusable URL: ${row.url}` : "No source URL"}</p>}
          </div>
          {row.sourceFailure && (
            <div className="rounded border border-red-200 bg-red-50 p-2">
              <p className="text-xs font-semibold text-red-800 mb-1">Source failure</p>
              <KV obj={row.sourceFailure} testId={`text-source-failure-${key}`} />
            </div>
          )}
          <div>
            <p className="text-xs font-semibold text-muted-foreground uppercase tracking-wide mb-1">Evidence</p>
            <KV obj={row.evidence} testId={`text-evidence-${key}`} />
          </div>
          {row.candidateEvidence.length > 0 && (
            <div>
              <p className="text-xs font-semibold text-muted-foreground uppercase tracking-wide mb-1">Candidate evidence</p>
              <div className="grid gap-2 sm:grid-cols-2">
                {row.candidateEvidence.map((c, i) => (
                  <div key={i} className="rounded border bg-muted/30 p-2">
                    <p className="text-[11px] font-medium mb-1">Candidate {i + 1}</p>
                    <KV obj={c} testId={`text-candidate-${key}-${i}`} />
                  </div>
                ))}
              </div>
            </div>
          )}
          {row.id === null ? (
            <p className="text-xs rounded border border-slate-200 bg-slate-50 p-2 text-slate-700" data-testid={`text-ledger-note-${key}`}>
              This catalogue ledger entry has no course record, so it cannot be rechecked or confirmed here. Add its official course URL through the existing assistant course-URL flow. No developer configuration change is needed.
            </p>
          ) : (
            <div className="space-y-2">
              <div className="grid gap-2 sm:grid-cols-2">
                <Can permission="scraping.trigger">
                  <div className="rounded border p-2">
                    <Button size="sm" variant="outline" disabled={busy} onClick={() => { setFeedback(null); recheck.mutate({ rowId: row.id as number, params: { universityId } }); }} data-testid={`button-recheck-${key}`}>
                      {recheck.isPending ? <Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" /> : <RefreshCw className="w-3.5 h-3.5 mr-1.5" />}
                      Recheck official page
                    </Button>
                    <p className="text-[11px] text-muted-foreground mt-1">Reads the current official page. An existing hold stays in place.</p>
                  </div>
                </Can>
                {!excluded && (
                  <Can permission="staged.approve">
                    <div className="rounded border border-emerald-200 p-2">
                      <Button size="sm" variant="outline" className="border-emerald-300 text-emerald-800" disabled={busy} onClick={() => { setFeedback(null); confirm.mutate({ rowId: row.id as number, params: { universityId } }); }} data-testid={`button-confirm-${key}`}>
                        {confirm.isPending ? <Loader2 className="w-3.5 h-3.5 mr-1.5 animate-spin" /> : <ShieldCheck className="w-3.5 h-3.5 mr-1.5" />}
                        Confirm for normal review
                      </Button>
                      <p className="text-[11px] text-muted-foreground mt-1">Re-verifies, then releases only a complete eligible offering into normal review. Never approves or publishes.</p>
                    </div>
                  </Can>
                )}
              </div>
              {excluded && <p className="text-[11px] text-muted-foreground">Excluded offerings cannot be released, approved or published from here.</p>}
            </div>
          )}
          {feedback && (
            <div role={feedback.tone === "err" ? "alert" : "status"} className={`text-xs rounded p-2 ${feedback.tone === "err" ? "bg-red-50 text-red-800 border border-red-200" : "bg-emerald-50 text-emerald-800 border border-emerald-200"}`}>
              {feedback.text}
              {feedback.unmet && feedback.unmet.length > 0 && (
                <ul className="mt-1 list-disc pl-4">
                  {feedback.unmet.map(u => <li key={u}>{readableReason(u)} <code className="font-mono">{u}</code></li>)}
                </ul>
              )}
            </div>
          )}
        </div>
      )}
    </li>
  );
}

export function ApplicationConfirmation({ selectedUni, onChanged }: { selectedUni?: string; onChanged?: () => void }) {
  const existingClient = useContext(QueryClientContext);
  const [fallbackClient] = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  const inner = (
    <Can permission="staged.view">
      <ApplicationConfirmationInner selectedUni={selectedUni} onChanged={onChanged} />
    </Can>
  );
  if (existingClient) return inner;
  return <QueryClientProvider client={fallbackClient}>{inner}</QueryClientProvider>;
}

function ApplicationConfirmationInner({ selectedUni, onChanged }: { selectedUni?: string; onChanged?: () => void }) {
  const qc = useQueryClient();
  const [uni, setUni] = useState(() => {
    if (selectedUni) return selectedUni;
    try {
      return window.localStorage.getItem("confirmation-selected-uni:v1") || "";
    } catch {
      return "";
    }
  });
  const [assistantOpen, setAssistantOpen] = useState(() => {
    try {
      return window.localStorage.getItem("confirmation-assistant-open:v1") === "1";
    } catch {
      return false;
    }
  });
  const [assistantJobId, setAssistantJobId] = useState<string | null>(null);
  const touched = useRef(false);
  useEffect(() => { if (!touched.current && selectedUni) setUni(selectedUni); }, [selectedUni]);
  const [offset, setOffset] = useState(0);
  const polls = useRef(0);
  const onChangedRef = useRef(onChanged);
  onChangedRef.current = onChanged;

  const { data: uniData } = useListUniversities({ limit: 250 });
  const [uniCounts, setUniCounts] = useState<Record<number, { pending: number; held: number }>>({});
  useEffect(() => {
    let cancelled = false;
    const base = (import.meta.env.BASE_URL || "/").replace(/\/?$/, "/");
    fetch(`${base}api/scrape/university-results`, { cache: "no-store", credentials: "include" })
      .then((res) => (res.ok ? res.json() : null))
      .then((payload: { results?: Array<{ universityId: number; pendingCount: number; heldCount: number }> } | null) => {
        if (cancelled || !payload?.results) return;
        const map: Record<number, { pending: number; held: number }> = {};
        for (const r of payload.results) {
          if (r.pendingCount > 0 || r.heldCount > 0) {
            map[r.universityId] = { pending: r.pendingCount, held: r.heldCount };
          }
        }
        setUniCounts(map);
        // Default to the first university with held or pending rows when none is selected yet.
        if (!touched.current && !uni) {
          const preferred =
            payload.results.find((r) => r.heldCount > 0) ??
            payload.results.find((r) => r.pendingCount > 0);
          if (preferred) {
            setUni(String(preferred.universityId));
          }
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const universityId = Number(uni);
  const params = { universityId, offset, limit: PAGE_SIZE };
  const enabled = Number.isFinite(universityId) && universityId > 0;
  useEffect(() => { polls.current = 0; }, [uni, offset]);
  const q = useListApplicationReview(params, {
    query: {
      queryKey: getListApplicationReviewQueryKey(params),
      enabled,
      refetchOnMount: "always",
      refetchInterval: () => (polls.current++ < MAX_POLLS ? POLL_MS : false),
    },
  });
  const data = q.data;

  const unis = useMemo(
    () =>
      [...(uniData?.data ?? [])].sort((a, b) => {
        const ca = uniCounts[a.id];
        const cb = uniCounts[b.id];
        const aScore = (ca?.held ?? 0) * 10 + (ca?.pending ?? 0);
        const bScore = (cb?.held ?? 0) * 10 + (cb?.pending ?? 0);
        if (aScore !== bScore) return bScore - aScore;
        return a.name.localeCompare(b.name);
      }),
    [uniData, uniCounts],
  );
  const [providerOpen, setProviderOpen] = useState(false);
  const [providerSearch, setProviderSearch] = useState("");
  const providerInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (providerOpen) {
      setTimeout(() => providerInputRef.current?.focus(), 0);
    } else {
      setProviderSearch("");
    }
  }, [providerOpen]);

  const filteredUnis = useMemo(() => {
    const query = providerSearch.trim().toLowerCase();
    if (!query) return unis;
    return unis.filter((u) => u.name.toLowerCase().includes(query));
  }, [unis, providerSearch]);

  const selectedProvider = useMemo(
    () => unis.find((u) => String(u.id) === uni) ?? null,
    [unis, uni],
  );

  const selectProvider = (nextId: string) => {
    touched.current = true;
    setUni(nextId);
    try {
      if (nextId) window.localStorage.setItem("confirmation-selected-uni:v1", nextId);
      else window.localStorage.removeItem("confirmation-selected-uni:v1");
    } catch {
      // ignore storage failures
    }
    setOffset(0);
    setProviderOpen(false);
    setProviderSearch("");
  };

  useEffect(() => {
    if (!enabled) {
      setAssistantJobId(null);
      return;
    }
    let cancelled = false;
    const base = (import.meta.env.BASE_URL || "/").replace(/\/?$/, "/");
    fetch(`${base}api/scrape/universities/${universityId}/assistant-job`, { credentials: "include" })
      .then((res) => (res.ok ? res.json() : null))
      .then((payload: { jobId?: string | null } | null) => {
        if (!cancelled) setAssistantJobId(payload?.jobId ?? null);
      })
      .catch(() => {
        if (!cancelled) setAssistantJobId(null);
      });
    return () => {
      cancelled = true;
    };
  }, [enabled, universityId]);

  const toggleConfirmationAssistant = () => {
    setAssistantOpen((prev) => {
      const next = !prev;
      try {
        if (next) window.localStorage.setItem("confirmation-assistant-open:v1", "1");
        else window.localStorage.removeItem("confirmation-assistant-open:v1");
      } catch {
        // ignore storage failures
      }
      return next;
    });
  };

  const handleDone = () => {
    void qc.invalidateQueries({ queryKey: getListApplicationReviewQueryKey() });
    void qc.invalidateQueries({
      predicate: (query) => {
        const k = query.queryKey[0];
        return typeof k === "string" && /staged|history|review/i.test(k);
      },
    });
    onChangedRef.current?.();
  };

  const buckets = data?.catalogueBuckets ?? null;
  const total = data?.total ?? 0;

  return (
    <Card data-testid="card-application-confirmation">
      <CardHeader className="pb-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <CardTitle className="text-base flex items-center gap-2"><AlertTriangle className="w-4 h-4 text-amber-600" />Needs confirmation</CardTitle>
            <p className="text-xs text-muted-foreground mt-0.5">Held and excluded application offerings. Missing facts are kept missing rather than guessed.</p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
          {enabled && assistantJobId && (
            <Can permission="scraping.trigger">
              <Button
                type="button"
                size="sm"
                variant={assistantOpen ? "default" : "outline"}
                data-testid="button-confirmation-assistant"
                onClick={toggleConfirmationAssistant}
              >
                <Bot className="w-3.5 h-3.5 mr-1.5" />
                Assistant
              </Button>
            </Can>
          )}
          <Popover open={providerOpen} onOpenChange={setProviderOpen}>
            <PopoverTrigger asChild>
              <Button
                type="button"
                variant="outline"
                role="combobox"
                aria-expanded={providerOpen}
                aria-label="Select provider"
                data-testid="select-confirmation-university"
                className="w-72 h-9 justify-between font-normal bg-white"
              >
                <span className={`truncate ${!selectedProvider ? "text-muted-foreground" : ""}`}>
                  {selectedProvider ? selectedProvider.name : "Select provider"}
                </span>
                <ChevronsUpDown className="ml-2 h-4 w-4 shrink-0 opacity-50" />
              </Button>
            </PopoverTrigger>
            <PopoverContent className="p-0 w-[--radix-popover-trigger-width] min-w-[288px]" align="end">
              <div className="flex flex-col">
                <div className="flex items-center border-b px-3 py-2">
                  <Search className="mr-2 h-4 w-4 shrink-0 text-muted-foreground" />
                  <input
                    ref={providerInputRef}
                    type="text"
                    value={providerSearch}
                    onChange={(e) => setProviderSearch(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && filteredUnis.length > 0) {
                        e.preventDefault();
                        selectProvider(String(filteredUnis[0].id));
                      }
                    }}
                    placeholder="Search provider…"
                    aria-label="Search provider"
                    data-testid="input-search-confirmation-university"
                    className="flex h-7 w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
                  />
                  {providerSearch && (
                    <button
                      type="button"
                      onClick={() => setProviderSearch("")}
                      aria-label="Clear search"
                      className="ml-1 rounded p-0.5 text-muted-foreground hover:text-foreground"
                    >
                      <X className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>
                <div role="listbox" aria-label="Providers" className="max-h-[300px] overflow-y-auto p-1">
                  {filteredUnis.length === 0 ? (
                    <div className="py-6 text-center text-sm text-muted-foreground">No provider found.</div>
                  ) : (
                    filteredUnis.map((u) => {
                      const isSelected = String(u.id) === uni;
                      return (
                        <button
                          key={u.id}
                          type="button"
                          role="option"
                          aria-selected={isSelected}
                          onClick={() => selectProvider(String(u.id))}
                          className="flex w-full items-center rounded-sm px-2 py-1.5 text-left text-sm hover:bg-accent hover:text-accent-foreground"
                        >
                          <Check className={`mr-2 h-4 w-4 shrink-0 ${isSelected ? "opacity-100" : "opacity-0"}`} />
                          <span className="truncate">{u.name}</span>
                        </button>
                      );
                    })
                  )}
                </div>
              </div>
            </PopoverContent>
          </Popover>
          </div>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        {enabled && assistantOpen && assistantJobId && (
          <Can permission="scraping.trigger">
            <div className="rounded-lg border bg-slate-50/70 p-3" data-testid="confirmation-assistant-panel">
              <ScrapePromptAssistant
                key={`confirmation-assistant-${assistantJobId}`}
                jobId={assistantJobId}
                onChanged={handleDone}
              />
            </div>
          </Can>
        )}
        {!enabled ? (
          <p className="text-sm text-muted-foreground py-6 text-center" data-testid="text-confirmation-no-provider">Select a provider to inspect held and excluded offerings.</p>
        ) : q.isLoading ? (
          <div className="space-y-2" data-testid="status-confirmation-loading">
            {[0, 1, 2].map(i => <div key={i} className="h-12 rounded-md bg-muted animate-pulse" />)}
          </div>
        ) : q.isError || !data ? (
          <div role="alert" className="rounded border border-red-200 bg-red-50 p-3 text-sm text-red-800 flex items-center justify-between gap-2">
            <span>{errorMessage(q.error).message || "Could not load review data."}</span>
            <Button size="sm" variant="outline" onClick={() => void q.refetch()} data-testid="button-confirmation-retry">Retry</Button>
          </div>
        ) : (
          <>
            <div className="flex flex-wrap gap-2 text-xs" data-testid="text-confirmation-summary">
              <Badge variant="outline" className="border-amber-200 bg-amber-50 text-amber-800">Held {data.held ?? 0}</Badge>
              <Badge variant="outline" className="border-red-200 bg-red-50 text-red-700">Excluded {data.excluded ?? 0}</Badge>
              <Badge variant="outline">Total {data.total ?? 0}</Badge>
              {q.isFetching && <Loader2 className="w-3.5 h-3.5 animate-spin text-muted-foreground" />}
            </div>
            {Object.keys(data.reasonCounts ?? {}).length > 0 && (
              <div className="flex flex-wrap gap-1.5">
                {Object.entries(data.reasonCounts ?? {}).map(([c, n]) => (
                  <span key={c} className="text-[11px] rounded border px-1.5 py-0.5 bg-muted/40" title={c}>{readableReason(c)}: <strong>{n}</strong></span>
                ))}
              </div>
            )}
            <div className="rounded border p-2 text-xs space-y-1" data-testid="text-catalogue-coverage">
              {buckets ? (
                <>
                  <div className="flex flex-wrap gap-3">
                    {Object.entries(buckets).map(([b, n]) => <span key={b}><span className="text-muted-foreground">{readableReason(b)}:</span> <strong>{n}</strong></span>)}
                    <span><span className="text-muted-foreground">Unaccounted:</span> <strong>{data.catalogueUnaccounted ?? "unknown"}</strong></span>
                  </div>
                  <p className="text-muted-foreground">
                    Coverage {data.catalogueUnaccounted === 0 ? "fully accounted" : "has unaccounted entries"}. Verification {data.verificationComplete ? "complete" : "not complete"}; accounted coverage alone is not verification.
                  </p>
                </>
              ) : (
                <p className="text-muted-foreground">Catalogue check has not run for this provider. No catalogue result is available{data.verificationComplete ? "" : " and verification is not complete"}.</p>
              )}
            </div>
            {(data.rows ?? []).length === 0 ? (
              <p className="text-sm text-muted-foreground py-4 text-center" data-testid="text-confirmation-empty">No held or excluded offerings on this page.</p>
            ) : (
              <ul className="space-y-1.5">
                {(data.rows ?? []).map((r, i) => <ReviewRow key={r.id ?? `l${i}`} row={r} index={offset + i} universityId={universityId} onDone={handleDone} />)}
              </ul>
            )}
            {total > PAGE_SIZE && (
              <div className="flex items-center justify-between text-xs">
                <span className="text-muted-foreground">{offset + 1}-{Math.min(offset + PAGE_SIZE, total)} of {total}</span>
                <div className="flex gap-2">
                  <Button size="sm" variant="outline" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))} data-testid="button-confirmation-prev">Previous</Button>
                  <Button size="sm" variant="outline" disabled={offset + PAGE_SIZE >= total} onClick={() => setOffset(offset + PAGE_SIZE)} data-testid="button-confirmation-next">Next</Button>
                </div>
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
