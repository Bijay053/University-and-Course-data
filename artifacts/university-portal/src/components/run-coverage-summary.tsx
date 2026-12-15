import React from "react";
import { AlertTriangle, CheckCircle2, Layers } from "lucide-react";
import { readableReason } from "@/components/application-confirmation";
import { Badge } from "@/components/ui/badge";

export type RunCoverageReport = {
  university_id?: number;
  catalogue_total?: number | null;
  found?: number;
  catalogue_gap_pct?: number | null;
  catalogue_gap_warning?: boolean;
  eligible?: number;
  pending?: number;
  held?: number;
  excluded?: number;
  tbc_courses?: number;
  tbc_by_field?: Record<string, number>;
  new?: number;
  updated?: number;
  unchanged_already_live?: number;
  superseded?: number;
  pending_pct?: number;
  meets_90_pct_target?: boolean;
  hold_reasons?: Record<string, number>;
};

export type ReviewRunBreakdownItem = {
  jobId: string | null;
  label: string;
  count: number;
  status?: string | null;
  startedAt?: string | null;
  completedAt?: string | null;
  isCurrentJob?: boolean;
};

const MAX_VISIBLE_HOLD_REASONS = 5;

type Props = {
  report: RunCoverageReport | null | undefined;
};

/** Per-run coverage summary persisted in scrape_runtime_jobs.discovered_config.coverage_report. */
export function RunCoverageSummary({ report }: Props) {
  if (!report) return null;

  const eligible = typeof report.eligible === "number" ? report.eligible : 0;
  const pending = typeof report.pending === "number" ? report.pending : 0;
  const held = typeof report.held === "number" ? report.held : 0;
  const excluded = typeof report.excluded === "number" ? report.excluded : 0;
  const found = typeof report.found === "number" ? report.found : eligible + excluded;
  const catalogueTotal = typeof report.catalogue_total === "number" && report.catalogue_total > 0
    ? report.catalogue_total
    : null;
  const pendingPct = typeof report.pending_pct === "number"
    ? report.pending_pct
    : (eligible > 0 ? Math.round((pending / eligible) * 1000) / 10 : 0);
  const meetsTarget = typeof report.meets_90_pct_target === "boolean"
    ? report.meets_90_pct_target
    : (eligible > 0 && pendingPct >= 90);

  const sortedHoldReasons = Object.entries(report.hold_reasons ?? {})
    .filter(([, count]) => typeof count === "number" && count > 0)
    .sort((a, b) => b[1] - a[1]);
  const topHoldReasons = sortedHoldReasons.slice(0, MAX_VISIBLE_HOLD_REASONS);
  const extraHoldReasonCount = Math.max(0, sortedHoldReasons.length - topHoldReasons.length);

  return (
    <div
      className="rounded-md border border-slate-200 bg-slate-50/80 px-3 py-2 text-xs text-slate-900"
      data-testid="run-coverage-summary"
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium text-slate-700">Run coverage:</span>
        <strong data-testid="run-coverage-pending-pct">
          {pendingPct.toFixed(1)}% pending
        </strong>
        <span className="text-slate-600">
          ({pending}/{eligible} eligible)
        </span>
        {eligible === 0 ? (
          <Badge
            variant="outline"
            className="border-slate-300 bg-white text-slate-700 font-medium"
            data-testid="run-coverage-target-badge"
          >
            No eligible courses
          </Badge>
        ) : meetsTarget ? (
          <Badge
            variant="outline"
            className="border-emerald-300 bg-emerald-50 text-emerald-800 font-medium"
            data-testid="run-coverage-target-badge"
          >
            <CheckCircle2 className="w-3 h-3 mr-1 shrink-0" />
            90% target met
          </Badge>
        ) : (
          <Badge
            variant="outline"
            className="border-amber-300 bg-amber-50 text-amber-900 font-medium"
            data-testid="run-coverage-target-badge"
          >
            <AlertTriangle className="w-3 h-3 mr-1 shrink-0" />
            Below 90% target
          </Badge>
        )}
        <span className="text-slate-600" data-testid="run-coverage-counts">
          {catalogueTotal !== null && (
            <>Catalogue {catalogueTotal} &middot; </>
          )}
          Found {found} &middot; Eligible {eligible} &middot; Pending {pending} &middot; Held {held} &middot; Excluded {excluded}
        </span>
        {report.catalogue_gap_warning && typeof report.catalogue_gap_pct === "number" && (
          <Badge
            variant="outline"
            className="border-amber-300 bg-amber-50 text-amber-900 font-medium"
            data-testid="run-coverage-catalogue-gap"
          >
            Catalogue gap {report.catalogue_gap_pct.toFixed(1)}%
          </Badge>
        )}
      </div>
      {topHoldReasons.length > 0 && (
        <div
          className="mt-1.5 flex flex-wrap items-center gap-1.5"
          data-testid="run-coverage-hold-reasons"
        >
          <span className="text-slate-600 font-medium">Top hold reasons:</span>
          {topHoldReasons.map(([code, count]) => (
            <span
              key={code}
              title={code}
              data-reason-code={code}
              className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white px-1.5 py-0.5 text-[11px] text-slate-800"
            >
              <span>{readableReason(code)}</span>
              <strong className="font-semibold text-slate-950">{count}</strong>
            </span>
          ))}
          {extraHoldReasonCount > 0 && (
            <span className="text-[11px] text-slate-500">
              +{extraHoldReasonCount} more
            </span>
          )}
        </div>
      )}
    </div>
  );
}

function formatRunDate(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) return null;
  return new Date(parsed).toISOString().replace("T", " ").slice(0, 16) + " UTC";
}

/** Per-run breakdown of pending review entries across all runs for a university. */
export function ReviewRunBreakdown({ runs }: { runs: ReviewRunBreakdownItem[] | null | undefined }) {
  if (!runs || runs.length === 0) return null;

  const totalPending = runs.reduce((sum, run) => sum + run.count, 0);

  return (
    <details
      className="rounded-md border border-blue-200 bg-blue-50/60 px-3 py-2 text-xs text-slate-900"
      open={runs.length > 1 && runs.length <= 6}
      data-testid="review-run-breakdown"
    >
      <summary className="cursor-pointer font-medium text-blue-950 flex items-center gap-1.5">
        <Layers className="w-3.5 h-3.5 text-blue-700 shrink-0" />
        <span>
          Pending rows by run: {totalPending} {totalPending === 1 ? "entry" : "entries"} across{" "}
          {runs.length} {runs.length === 1 ? "run" : "runs"}
        </span>
      </summary>
      <div className="mt-2 flex flex-wrap gap-1.5" data-testid="review-run-breakdown-list">
        {runs.map((run, idx) => {
          const ts = formatRunDate(run.completedAt ?? run.startedAt);
          return (
            <span
              key={run.jobId ?? `import-${idx}`}
              data-run-job-id={run.jobId ?? "none"}
              title={[run.label, run.jobId, run.status, ts].filter(Boolean).join(" · ")}
              className={`inline-flex items-center gap-1.5 rounded border px-2 py-0.5 text-[11px] ${
                run.isCurrentJob
                  ? "border-blue-300 bg-blue-100/80 text-blue-950 font-medium"
                  : "border-slate-200 bg-white text-slate-800"
              }`}
            >
              <span>{run.label}</span>
              {ts && <span className="text-slate-500">{ts.slice(5, 10)}</span>}
              <strong className="font-semibold text-slate-950">{run.count}</strong>
            </span>
          );
        })}
      </div>
    </details>
  );
}
