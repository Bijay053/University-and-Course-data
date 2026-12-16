import { useCallback, useEffect, useState } from "react";
import { CheckCircle2, ChevronDown, ChevronUp, ExternalLink, Loader2, ShieldAlert, ShieldCheck } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";

export interface AccuracyGateException {
  key: string;
  check: "coverage" | "evidence" | "no_false_tbc" | "eligibility" | "sanity";
  courseId: number | null;
  courseName: string;
  courseStatus: string;
  field: string;
  portalValue: string;
  pageValue: string;
  reason: string;
  sourceUrl: string;
  accepted: boolean;
}

export interface AccuracyGateReport {
  universityId: number;
  universityName: string;
  checkedAt: string;
  liveChecked: boolean;
  pagesFetched: number;
  pagesFailed: number;
  status: "PASS" | "FAIL";
  canApprove: boolean;
  summary: {
    pending: number;
    approved: number;
    held: number;
    excluded: number;
    unaccounted: number;
    exceptionCount: number;
    acceptedCount: number;
    unresolvedCount: number;
    unresolvedByCheck: Record<string, number>;
  };
  exceptions: AccuracyGateException[];
}

export function AccuracyGatePanel({
  universityId,
  onGateChange,
}: {
  universityId: number | null | undefined;
  onGateChange: (report: AccuracyGateReport | null) => void;
}) {
  const [report, setReport] = useState<AccuracyGateReport | null>(null);
  const [loading, setLoading] = useState(false);
  const [running, setRunning] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [togglingKey, setTogglingKey] = useState<string | null>(null);

  const loadGate = useCallback(async (uid: number) => {
    setLoading(true);
    try {
      const res = await fetch(`/api/scrape/accuracy-gate/${uid}`, { credentials: "include" });
      if (res.ok) {
        const data = (await res.json()) as AccuracyGateReport;
        setReport(data);
        onGateChange(data);
      }
    } finally {
      setLoading(false);
    }
  }, [onGateChange]);

  useEffect(() => {
    if (!universityId) {
      setReport(null);
      onGateChange(null);
      return;
    }
    void loadGate(universityId);
  }, [universityId, loadGate, onGateChange]);

  const runLiveAudit = async () => {
    if (!universityId) return;
    setRunning(true);
    try {
      const res = await fetch(`/api/scrape/accuracy-gate/${universityId}/run?live=true`, {
        method: "POST",
        credentials: "include",
      });
      if (res.ok) {
        const data = (await res.json()) as AccuracyGateReport;
        setReport(data);
        onGateChange(data);
        if (!data.canApprove) setExpanded(true);
      }
    } finally {
      setRunning(false);
    }
  };

  const toggleAccept = async (exc: AccuracyGateException) => {
    if (!universityId) return;
    setTogglingKey(exc.key);
    try {
      const res = await fetch(`/api/scrape/accuracy-gate/${universityId}/accept`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ exceptionKey: exc.key, accept: !exc.accepted }),
      });
      if (res.ok) {
        const data = (await res.json()) as AccuracyGateReport;
        setReport(data);
        onGateChange(data);
      }
    } finally {
      setTogglingKey(null);
    }
  };

  if (!universityId) return null;

  const passed = Boolean(report?.canApprove);
  const unresolved = report?.summary.unresolvedCount ?? 0;

  return (
    <div
      className={`rounded-lg border p-3 text-sm ${
        passed ? "border-green-200 bg-green-50/70" : "border-amber-300 bg-amber-50/70"
      }`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          {passed ? (
            <ShieldCheck className="w-4 h-4 text-green-700 shrink-0" />
          ) : (
            <ShieldAlert className="w-4 h-4 text-amber-700 shrink-0" />
          )}
          <span className="font-semibold text-gray-900">Accuracy Gate</span>
          {loading ? (
            <Badge variant="outline" className="text-xs">Loading…</Badge>
          ) : report ? (
            passed ? (
              <Badge className="bg-green-600 text-white text-xs">
                PASS{report.summary.acceptedCount > 0 ? ` (${report.summary.acceptedCount} accepted)` : ""}
              </Badge>
            ) : (
              <Badge className="bg-red-600 text-white text-xs">
                FAIL · {unresolved} unresolved exception{unresolved === 1 ? "" : "s"}
              </Badge>
            )
          ) : null}
          {report && (
            <span className="text-xs text-muted-foreground">
              {report.liveChecked ? `Live audited (${report.pagesFetched} pages)` : "Baseline DB check — run live audit before approving"}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2">
          {report && report.exceptions.length > 0 && (
            <Button size="sm" variant="outline" onClick={() => setExpanded((v) => !v)}>
              {expanded ? <ChevronUp className="w-3.5 h-3.5 mr-1" /> : <ChevronDown className="w-3.5 h-3.5 mr-1" />}
              {expanded ? "Hide" : "Show"} Exceptions ({report.exceptions.length})
            </Button>
          )}
          <Button size="sm" variant="outline" onClick={runLiveAudit} disabled={running}>
            {running ? <Loader2 className="w-3.5 h-3.5 mr-1 animate-spin" /> : <CheckCircle2 className="w-3.5 h-3.5 mr-1" />}
            {running ? "Auditing live pages…" : "Run Live Audit"}
          </Button>
        </div>
      </div>

      {report && !passed && (
        <div className="mt-1.5 text-xs text-amber-900">
          Approve is disabled until the live audit passes or every exception below is explicitly accepted.
          {" "}
          {Object.entries(report.summary.unresolvedByCheck)
            .filter(([, n]) => n > 0)
            .map(([k, n]) => `${k.replace(/_/g, " ")}: ${n}`)
            .join(" · ")}
        </div>
      )}

      {expanded && report && report.exceptions.length > 0 && (
        <div className="mt-3 max-h-72 overflow-y-auto rounded border bg-white">
          <table className="w-full text-xs">
            <thead className="bg-slate-50 text-left border-b sticky top-0">
              <tr>
                <th className="p-2">Check</th>
                <th className="p-2">Course</th>
                <th className="p-2">Field</th>
                <th className="p-2">Portal Value</th>
                <th className="p-2">Page Value / Reason</th>
                <th className="p-2">Source</th>
                <th className="p-2 text-right">Accept</th>
              </tr>
            </thead>
            <tbody className="divide-y">
              {report.exceptions.map((exc) => (
                <tr key={exc.key} className={exc.accepted ? "bg-green-50/40 text-muted-foreground" : ""}>
                  <td className="p-2 font-mono whitespace-nowrap">{exc.check}</td>
                  <td className="p-2 font-medium">{exc.courseName}</td>
                  <td className="p-2 font-mono">{exc.field}</td>
                  <td className="p-2">{exc.portalValue || "—"}</td>
                  <td className="p-2">
                    <div>{exc.pageValue || "—"}</div>
                    <div className="text-[11px] text-muted-foreground">{exc.reason}</div>
                  </td>
                  <td className="p-2 whitespace-nowrap">
                    {exc.sourceUrl ? (
                      <a href={exc.sourceUrl} target="_blank" rel="noreferrer" className="text-blue-600 hover:underline inline-flex items-center gap-0.5">
                        Source <ExternalLink className="w-3 h-3" />
                      </a>
                    ) : "—"}
                  </td>
                  <td className="p-2 text-right whitespace-nowrap">
                    <Button
                      size="sm"
                      variant={exc.accepted ? "secondary" : "outline"}
                      className="h-6 px-2 text-[11px]"
                      disabled={togglingKey === exc.key}
                      onClick={() => toggleAccept(exc)}
                    >
                      {togglingKey === exc.key ? "…" : exc.accepted ? "Accepted" : "Accept"}
                    </Button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
