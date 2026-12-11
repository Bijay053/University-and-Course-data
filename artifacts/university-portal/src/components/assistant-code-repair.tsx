import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { getFetchErrorMessage, readResponseJson } from "@/lib/readResponseJson";
import { CodeBlock } from "./assistant-markdown";

export type CodeRepairRef = { id: string; field: string; reused?: boolean };

type RowDiff = {
  rowId: number; name: string; url: string; stored: unknown;
  currentExtractor: unknown; draftedExtractor: unknown; status: "fixed" | "still_malformed" | "not_reproduced";
};
export type CodeRepair = {
  id: string; field: string; fieldLabel: string; status: string; phase: string; error: string | null;
  rung?: string; rungLabel?: string; proactive?: boolean;
  diagnosis: { reproduced?: number; affectedPages?: number; controlPages?: number; isolation?: string;
    model?: { diagnosis?: string; explanation?: string; risk?: string; risk_reason?: string } | null } | null;
  summary?: {
    rung?: string; rungLabel?: string; cause?: string; explanation?: string;
    filesChanged?: string[]; risk?: string; riskReason?: string;
    crossUniversity?: { universitiesChecked: number; pagesReplayed: number; droppedEligible: number; newWrongValues: number; passed: boolean };
    cost?: { tokens: number; usd: number; elapsedSeconds: number; tokenCap?: number; hardTokenCeiling?: number; usdCap?: number; hardUsdCeiling?: number };
  } | null;
  cost?: {
    tokens: number; usd: number; elapsedSeconds?: number;
    tokenCap?: number; hardTokenCeiling?: number; usdCap?: number; hardUsdCeiling?: number;
  } | null;
  checkpoint?: {
    attempt: number; tokensUsed: number; usdUsed?: number; tokenCap?: number;
    hardTokenCeiling?: number; stopReason?: string | null; resumedCount?: number;
  } | null;
  sharedGateScope?: {
    sharedFiles?: string[]; primaryUniversity?: string;
    coAffectedUniversities?: { universityId: number; universityName: string; heldCount: number; sampleReasons?: string[] }[];
  } | null;
  developerBrief?: { blockedBy: string; details: string; acceptanceCriteria: string[]; category: string; markdown: string } | null;
  patch: string | null; patchSha256: string | null; files: string[];
  validation: { passed?: boolean; reasons?: string[]; fixed?: number; controls?: number; rows?: RowDiff[];
    crossUniversity?: { universitiesChecked: number; pagesReplayed: number; droppedEligible: number; newWrongValues: number; passed: boolean };
    tests?: { suites: string[]; total: number; newFailures: string[]; preexistingFailures: string[] } } | null;
  releaseRevision: string | null;
  release: { error?: string; output?: string; versionId?: string; rollbackId?: string } | null;
  reextraction: { updated: number; rows: { rowId: number; status: string; detail?: string }[] } | null;
  canRelease: boolean;
  canRollback?: boolean;
  canContinue?: boolean;
};

const RUNNING = new Set(["queued", "diagnosing", "drafting", "validating", "release_approved", "releasing", "released", "reextracting"]);
// A production release can take a long time; poll it less often.
const RELEASE_STATES = new Set(["release_approved", "releasing"]);
const STATUS_TEXT: Record<string, string> = {
  queued: "Queued", diagnosing: "Diagnosing", drafting: "Drafting fix", validating: "Testing in sandbox",
  passed: "Passed — awaiting admin release", failed: "No safe fix", no_code_change: "No code change needed",
  config_applied: "Config auto-applied", rolled_back: "Rolled back", rollback_requested: "Rollback requested",
  escalated: "Escalated — developer brief",
  release_approved: "Release approved", releasing: "Releasing", released: "Released", release_failed: "Release failed",
  reextracting: "Re-extracting pending rows", completed: "Completed",
};

const show = (value: unknown): string => {
  if (value === null || value === undefined || value === "") return "blank";
  if (Array.isArray(value)) return value.length ? value.map(show).join(", ") : "blank";
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>).filter(
      ([, v]) => v !== null && v !== undefined && v !== "",
    );
    return entries.length ? entries.map(([k, v]) => `${k}: ${show(v)}`).join(", ") : "blank";
  }
  return String(value);
};

/** Live status of one sandbox-validated scraper repair. Release is owner-only and explicit. */
export function AssistantCodeRepair({ jobId, repairRef }: { jobId: string; repairRef: CodeRepairRef }) {
  const url = `/api/scrape/jobs/${encodeURIComponent(jobId)}/assistant/code-repairs/${encodeURIComponent(repairRef.id)}`;
  const [repair, setRepair] = useState<CodeRepair | null>(null);
  const [error, setError] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const mounted = useRef(true);
  // Bumped after an owner approval so polling resumes through release and re-extraction.
  const [pollGeneration, setPollGeneration] = useState(0);

  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = async () => {
      try {
        const response = await fetch(url, { credentials: "include", signal: controller.signal });
        if (!response.ok) throw new Error(await getFetchErrorMessage(response));
        const value = await readResponseJson<CodeRepair>(response);
        if (!value) throw new Error("Repair status was empty.");
        if (controller.signal.aborted) return;
        setRepair(value); setError("");
        if (RUNNING.has(value.status)) timer = setTimeout(load, RELEASE_STATES.has(value.status) ? 15000 : 5000);
      } catch (e) {
        if (controller.signal.aborted) return;
        setError(String(e instanceof Error ? e.message : e));
        timer = setTimeout(load, 15000);
      }
    };
    void load();
    return () => { mounted.current = false; controller.abort(); if (timer) clearTimeout(timer); };
  }, [url, pollGeneration]);

  const release = async () => {
    if (!repair) return;
    setBusy(true); setError("");
    try {
      const response = await fetch(`${url}/release`, {
        method: "POST", credentials: "include", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ patchSha256: repair.patchSha256, confirm: true }),
      });
      if (!response.ok) throw new Error(await getFetchErrorMessage(response));
      const value = await readResponseJson<CodeRepair>(response);
      if (value && mounted.current) { setRepair(value); setPollGeneration((n) => n + 1); }
    } catch (e) { if (mounted.current) setError(String(e instanceof Error ? e.message : e)); }
    finally { if (mounted.current) { setBusy(false); setConfirming(false); } }
  };

  const rollback = async () => {
    if (!repair) return;
    setBusy(true); setError("");
    try {
      const response = await fetch(`${url}/rollback`, {
        method: "POST", credentials: "include", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirm: true }),
      });
      if (!response.ok) throw new Error(await getFetchErrorMessage(response));
      const value = await readResponseJson<CodeRepair>(response);
      if (value && mounted.current) { setRepair(value); }
    } catch (e) { if (mounted.current) setError(String(e instanceof Error ? e.message : e)); }
    finally { if (mounted.current) setBusy(false); }
  };

  const continueRepair = async () => {
    if (!repair) return;
    setBusy(true); setError("");
    try {
      const response = await fetch(`${url}/continue`, {
        method: "POST", credentials: "include", headers: { "Content-Type": "application/json" },
      });
      if (!response.ok) throw new Error(await getFetchErrorMessage(response));
      const value = await readResponseJson<CodeRepair>(response);
      if (value && mounted.current) { setRepair(value); setPollGeneration((n) => n + 1); }
    } catch (e) { if (mounted.current) setError(String(e instanceof Error ? e.message : e)); }
    finally { if (mounted.current) setBusy(false); }
  };

  const v = repair?.validation;
  const cross = repair?.summary?.crossUniversity ?? v?.crossUniversity;
  const brief = repair?.developerBrief;
  const costInfo = repair?.cost ?? repair?.summary?.cost;
  const sharedScope = repair?.sharedGateScope;
  return (
    <section className="mt-3 rounded-xl border border-sky-200 bg-sky-50/70 p-3 text-[12.5px] text-slate-900"
      aria-label="Scraper code repair" data-testid={`code-repair-${repairRef.id}`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="flex-1 font-medium">
          {repair?.proactive ? "Proactive repair · " : "Scraper fix · "}{repair?.fieldLabel ?? repairRef.field}
        </span>
        {repair?.rungLabel && (
          <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[10.5px] text-slate-700" data-testid={`code-repair-rung-${repairRef.id}`}>
            {repair.rungLabel}
          </span>
        )}
        <span className="rounded-full bg-sky-100 px-2 py-0.5 font-mono text-[10.5px]" data-testid={`code-repair-status-${repairRef.id}`}>
          {repair ? STATUS_TEXT[repair.status] ?? repair.status : "Loading"}
        </span>
      </div>
      {repair?.phase && <p className="mt-1 text-slate-700">{repair.phase}</p>}
      {repair?.error && <p role="alert" className="mt-1 text-red-700">{repair.error}</p>}
      {error && <p role="alert" className="mt-1 text-red-700">{error}</p>}
      {brief && (
        <div className="mt-2 rounded-lg border border-amber-200 bg-amber-50/80 p-2.5 text-[12px]" data-testid={`code-repair-brief-${repairRef.id}`}>
          <p className="font-medium text-amber-950">Developer Brief</p>
          <p className="mt-1"><span className="font-medium">Blocked By: </span>{brief.blockedBy}</p>
          <p className="mt-1 whitespace-pre-line"><span className="font-medium">Details: </span>{brief.details}</p>
          <div className="mt-1">
            <span className="font-medium">Acceptance Criteria:</span>
            <ul className="list-disc pl-5">{brief.acceptanceCriteria.map((c, i) => <li key={i}>{c}</li>)}</ul>
          </div>
        </div>
      )}
      {repair?.diagnosis?.model?.diagnosis && <p className="mt-2"><span className="font-medium">Diagnosis: </span>{repair.diagnosis.model.diagnosis}</p>}
      {repair?.summary?.risk && (
        <p className="mt-1 text-[11.5px] text-slate-700">
          <span className="font-medium">Risk: </span>{repair.summary.risk}
          {repair.summary.riskReason ? ` — ${repair.summary.riskReason}` : ""}
        </p>
      )}
      {costInfo && (
        <p className="mt-1 text-[11.5px] text-slate-700" data-testid={`code-repair-cost-${repairRef.id}`}>
          <span className="font-medium">Cost: </span>
          ${Number(costInfo.usd ?? 0).toFixed(4)}
          {" · "}
          {Number(costInfo.tokens ?? 0).toLocaleString()}
          {costInfo.tokenCap ? ` / ${Number(costInfo.tokenCap).toLocaleString()}` : ""} tokens
          {costInfo.hardTokenCeiling ? ` (ceiling ${Number(costInfo.hardTokenCeiling).toLocaleString()})` : ""}
          {typeof costInfo.elapsedSeconds === "number" ? ` · ${costInfo.elapsedSeconds}s` : ""}
          {repair?.checkpoint?.attempt ? ` · Checkpoint attempt ${repair.checkpoint.attempt}` : ""}
        </p>
      )}
      {sharedScope?.coAffectedUniversities?.length ? (
        <p className="mt-1 text-[11.5px] text-slate-700" data-testid={`code-repair-shared-gate-${repairRef.id}`}>
          <span className="font-medium">Cross-university shared gate: </span>
          covers {sharedScope.primaryUniversity ? `${sharedScope.primaryUniversity}, ` : ""}
          {sharedScope.coAffectedUniversities.slice(0, 6).map(u => `${u.universityName} (${u.heldCount} held)`).join(", ")}
          {sharedScope.coAffectedUniversities.length > 6 ? ` + ${sharedScope.coAffectedUniversities.length - 6} more` : ""}
        </p>
      ) : null}
      {cross && (
        <p className="mt-1 text-[11.5px] text-slate-700" data-testid={`code-repair-cross-${repairRef.id}`}>
          Cross-university replay: {cross.universitiesChecked} universities · {cross.pagesReplayed} snapshots · {cross.newWrongValues} new wrong value(s) · {cross.droppedEligible} dropped eligible course(s)
        </p>
      )}
      {v?.rows?.length ? (
        <div className="mt-2 overflow-x-auto">
          <table className="w-full text-left text-[11.5px]" data-testid={`code-repair-diff-${repairRef.id}`}>
            <caption className="text-left font-medium">Affected pending rows, replayed from their stored pages</caption>
            <thead><tr><th className="pr-2">Course</th><th className="pr-2">Current extractor</th><th className="pr-2">With fix</th><th>Result</th></tr></thead>
            <tbody>{v.rows.map(row => (
              <tr key={row.rowId} className="align-top">
                <td className="pr-2">{row.name}</td>
                <td className="pr-2 text-red-800">{show(row.currentExtractor)}</td>
                <td className="pr-2 text-green-800">{show(row.draftedExtractor)}</td>
                <td>{row.status === "fixed" ? "Fixed" : row.status === "still_malformed" ? "Still wrong" : "Not reproduced"}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      ) : null}
      {v?.tests && <p className="mt-2">
        Regression suites: {v.tests.total} tests in {v.tests.suites.length} files · {v.tests.newFailures.length} new failure(s)
        {v.tests.preexistingFailures.length ? ` · ${v.tests.preexistingFailures.length} already failing before the change` : ""}
        {typeof v.controls === "number" ? ` · ${v.controls} unaffected control course(s) unchanged` : ""}
      </p>}
      {!v?.passed && v?.reasons?.length ? <ul className="mt-1 list-disc pl-5 text-amber-900">{v.reasons.slice(0, 6).map((r, i) => <li key={i}>{r}</li>)}</ul> : null}
      {repair?.patch && <details className="mt-2">
        <summary className="cursor-pointer font-medium">Drafted change ({repair.files.join(", ")})</summary>
        <div className="mt-1"><CodeBlock code={repair.patch} lang="diff" testId={`code-repair-patch-${repairRef.id}`} /></div>
      </details>}
      {repair?.release?.error && <p role="alert" className="mt-1 text-red-700">{repair.release.error}</p>}
      {repair?.reextraction && <p className="mt-2 text-green-800">
        Re-extracted {repair.reextraction.updated} of {repair.reextraction.rows.length} affected pending rows. Nothing was approved or published.
      </p>}
      {repair?.status === "passed" && !repair.canRelease && <p className="mt-2 text-slate-700">An admin or portal owner must release this fix before it affects scraping.</p>}
      <div className="mt-2 flex flex-wrap gap-2">
        {repair?.canContinue && (
          <Button size="sm" variant="outline" className="h-8 text-[12px]" disabled={busy} onClick={() => void continueRepair()}
            data-testid={`button-continue-code-repair-${repairRef.id}`}>Continue repair</Button>
        )}
        {repair?.canRelease && (
          <Button size="sm" className="h-8 text-[12px]" disabled={busy} onClick={() => setConfirming(true)}
            data-testid={`button-release-code-repair-${repairRef.id}`}>Approve release</Button>
        )}
        {repair?.canRollback && (
          <Button size="sm" variant="outline" className="h-8 text-[12px]" disabled={busy} onClick={() => void rollback()}
            data-testid={`button-rollback-code-repair-${repairRef.id}`}>Rollback</Button>
        )}
      </div>
      <AlertDialog open={confirming} onOpenChange={open => !busy && setConfirming(open)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Release this scraper fix to production?</AlertDialogTitle>
            <AlertDialogDescription>
              The exact change shown passed sandbox replay and regression tests. It will be published through the
              guarded release (signed rehearsal proof, unchanged data fingerprints). Afterwards the affected pending
              rows are re-extracted from their stored pages. Nothing is approved or published.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy}>Cancel</AlertDialogCancel>
            <AlertDialogAction disabled={busy} onClick={event => { event.preventDefault(); void release(); }}
              data-testid={`button-confirm-release-${repairRef.id}`}>Release</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </section>
  );
}
