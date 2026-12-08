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
  diagnosis: { reproduced?: number; affectedPages?: number; controlPages?: number; isolation?: string;
    model?: { diagnosis?: string; explanation?: string } | null } | null;
  patch: string | null; patchSha256: string | null; files: string[];
  validation: { passed?: boolean; reasons?: string[]; fixed?: number; controls?: number; rows?: RowDiff[];
    tests?: { suites: string[]; total: number; newFailures: string[]; preexistingFailures: string[] } } | null;
  releaseRevision: string | null;
  release: { error?: string; output?: string } | null;
  reextraction: { updated: number; rows: { rowId: number; status: string; detail?: string }[] } | null;
  canRelease: boolean;
};

const RUNNING = new Set(["queued", "diagnosing", "drafting", "validating", "release_approved", "releasing", "released", "reextracting"]);
// A production release can take a long time; poll it less often.
const RELEASE_STATES = new Set(["release_approved", "releasing"]);
const STATUS_TEXT: Record<string, string> = {
  queued: "Queued", diagnosing: "Diagnosing", drafting: "Drafting fix", validating: "Testing in sandbox",
  passed: "Passed — awaiting owner release", failed: "No safe fix", no_code_change: "No code change needed",
  release_approved: "Release approved", releasing: "Releasing", released: "Released", release_failed: "Release failed",
  reextracting: "Re-extracting pending rows", completed: "Completed",
};

const show = (value: unknown) =>
  Array.isArray(value) ? (value.length ? value.join(", ") : "blank") : value === null || value === undefined || value === "" ? "blank" : String(value);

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

  const v = repair?.validation;
  return (
    <section className="mt-3 rounded-xl border border-sky-200 bg-sky-50/70 p-3 text-[12.5px] text-slate-900"
      aria-label="Scraper code repair" data-testid={`code-repair-${repairRef.id}`}>
      <div className="flex items-center gap-2">
        <span className="flex-1 font-medium">Scraper fix · {repair?.fieldLabel ?? repairRef.field}</span>
        <span className="rounded-full bg-sky-100 px-2 py-0.5 font-mono text-[10.5px]" data-testid={`code-repair-status-${repairRef.id}`}>
          {repair ? STATUS_TEXT[repair.status] ?? repair.status : "Loading"}
        </span>
      </div>
      {repair?.phase && <p className="mt-1 text-slate-700">{repair.phase}</p>}
      {repair?.error && <p role="alert" className="mt-1 text-red-700">{repair.error}</p>}
      {error && <p role="alert" className="mt-1 text-red-700">{error}</p>}
      {repair?.diagnosis?.model?.diagnosis && <p className="mt-2"><span className="font-medium">Diagnosis: </span>{repair.diagnosis.model.diagnosis}</p>}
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
      {repair?.status === "passed" && !repair.canRelease && <p className="mt-2 text-slate-700">The portal owner must release this fix before it affects scraping.</p>}
      {repair?.canRelease && (
        <Button size="sm" className="mt-2 h-8 text-[12px]" disabled={busy} onClick={() => setConfirming(true)}
          data-testid={`button-release-code-repair-${repairRef.id}`}>Release to production</Button>
      )}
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
