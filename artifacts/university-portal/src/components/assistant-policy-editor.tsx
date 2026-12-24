import { useEffect, useState } from "react";
import { CheckCircle2, History, Loader2, Plus, RefreshCw, RotateCcw, Scale, ShieldCheck, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { getFetchErrorMessage, readResponseJson } from "@/lib/readResponseJson";

export const POLICY_BASE = "/api/scrape/assistant/eligibility-policy";

export type PolicyRuleKind = "include" | "exclude" | "tbc";
export type PolicyMatch = {
  target: "title_and_url" | "text" | "any";
  anyPatterns: string[];
  excludePatterns: string[];
  requireFullTime: boolean;
  requireOnCampus: boolean;
  requireInternationalFee: boolean;
  tbcField: "fee" | "english" | "intake" | null;
};
export type PolicyRule = {
  id: string;
  kind: PolicyRuleKind;
  title: string;
  plainEnglish: string;
  enabled: boolean;
  reasonCode: string;
  match: PolicyMatch;
};
export type PolicyHistoryEntry = { version: number; summary: string; createdAt: string | null; rules?: PolicyRule[] };
export type PolicyState = { version: number; rules: PolicyRule[]; history: PolicyHistoryEntry[]; summary: string; impact?: PolicyPreview };
export type PolicyPreview = {
  baseVersion: number;
  digest: string;
  total: number;
  changed: number;
  transitions: unknown;
  protectedCount: number;
};
type PreviewMode = { kind: "edit" } | { kind: "rollback"; targetVersion: number } | { kind: "revalidate" };

const newRule = (): PolicyRule => ({
  id: `rule_${Date.now().toString(36)}`,
  kind: "exclude",
  title: "",
  plainEnglish: "",
  enabled: true,
  reasonCode: "",
  match: { target: "title_and_url", anyPatterns: [], excludePatterns: [], requireFullTime: false,
    requireOnCampus: false, requireInternationalFee: false, tbcField: null },
});
const linesToList = (txt: string) => txt.split("\n").map(s => s.trim()).filter(Boolean);

/** Normalise transitions (array of {from,to,count} or map "a->b": n) to display rows. */
export function transitionRows(t: unknown): { label: string; count: number }[] {
  if (Array.isArray(t)) {
    return t.map((r, i) => {
      const o = (r ?? {}) as Record<string, unknown>;
      const label = o.from !== undefined || o.to !== undefined ? `${String(o.from ?? "?")} -> ${String(o.to ?? "?")}` : String(o.label ?? `#${i + 1}`);
      return { label, count: Number(o.count ?? 0) };
    });
  }
  if (t && typeof t === "object") return Object.entries(t as Record<string, unknown>).map(([k, v]) => ({ label: k, count: Number(v) || 0 }));
  return [];
}

async function post<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(`${POLICY_BASE}${path}`, {
    method: "POST", credentials: "include",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(await getFetchErrorMessage(res));
  const data = await readResponseJson<T>(res);
  if (!data) throw new Error("Policy service returned an empty response.");
  return data;
}

function RuleEditor({ rule, onChange, onDelete, disabled }: {
  rule: PolicyRule; onChange: (r: PolicyRule) => void; onDelete: () => void; disabled: boolean;
}) {
  const m = rule.match;
  const setMatch = (patch: Partial<PolicyMatch>) => onChange({ ...rule, match: { ...m, ...patch } });
  const id = rule.id;
  const input = "mt-0.5 block w-full rounded border border-slate-200 bg-white px-2 py-1 text-[11.5px]";
  return (
    <li className={`space-y-2 rounded-lg border p-2.5 ${rule.enabled ? "border-slate-200 bg-white" : "border-dashed border-slate-300 bg-slate-50 opacity-80"}`} data-testid={`policy-rule-${id}`}>
      <div className="flex flex-wrap items-center gap-2">
        <label className="inline-flex items-center gap-1">
          <input type="checkbox" checked={rule.enabled} disabled={disabled} onChange={e => onChange({ ...rule, enabled: e.target.checked })} data-testid={`toggle-policy-enabled-${id}`} />
          <span className="font-medium">Enabled</span>
        </label>
        <select value={rule.kind} disabled={disabled} onChange={e => onChange({ ...rule, kind: e.target.value as PolicyRuleKind })}
          className="rounded border border-slate-200 bg-white px-1.5 py-0.5" aria-label="Rule kind" data-testid={`select-policy-kind-${id}`}>
          <option value="include">Include</option><option value="exclude">Exclude</option><option value="tbc">Mark TBC</option>
        </select>
        <span className="font-mono text-[10.5px] text-slate-400">{id}</span>
        <Button type="button" size="sm" variant="ghost" className="ml-auto h-6 px-2 text-[11px] text-red-700" disabled={disabled}
          onClick={onDelete} data-testid={`button-policy-delete-${id}`}><Trash2 className="mr-1 h-3 w-3" />Delete</Button>
      </div>
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
        <label className="block"><span className="font-medium text-slate-700">Title</span>
          <input value={rule.title} disabled={disabled} onChange={e => onChange({ ...rule, title: e.target.value })} className={input} data-testid={`input-policy-title-${id}`} /></label>
        <label className="block"><span className="font-medium text-slate-700">Reason code</span>
          <input value={rule.reasonCode} disabled={disabled} onChange={e => onChange({ ...rule, reasonCode: e.target.value })} className={`${input} font-mono`} data-testid={`input-policy-reason-${id}`} /></label>
        <label className="block sm:col-span-2"><span className="font-medium text-slate-700">Plain-English rule</span>
          <textarea rows={2} value={rule.plainEnglish} disabled={disabled} onChange={e => onChange({ ...rule, plainEnglish: e.target.value })} className={input} data-testid={`input-policy-plain-${id}`} /></label>
        <label className="block"><span className="font-medium text-slate-700">Match against</span>
          <select value={m.target} disabled={disabled} onChange={e => setMatch({ target: e.target.value as PolicyMatch["target"] })} className={input} data-testid={`select-policy-target-${id}`}>
            <option value="title_and_url">Title and URL</option><option value="text">Page text</option><option value="any">Anything</option>
          </select></label>
        <label className="block"><span className="font-medium text-slate-700">TBC field</span>
          <select value={m.tbcField ?? ""} disabled={disabled} onChange={e => setMatch({ tbcField: (e.target.value || null) as PolicyMatch["tbcField"] })} className={input} data-testid={`select-policy-tbc-${id}`}>
            <option value="">None</option><option value="fee">Fee</option><option value="english">English</option><option value="intake">Intake</option>
          </select></label>
        <label className="block"><span className="font-medium text-slate-700">Match any pattern (one/line)</span>
          <textarea rows={2} value={m.anyPatterns.join("\n")} disabled={disabled} onChange={e => setMatch({ anyPatterns: linesToList(e.target.value) })} className={`${input} font-mono`} data-testid={`input-policy-any-${id}`} /></label>
        <label className="block"><span className="font-medium text-slate-700">Unless pattern (one/line)</span>
          <textarea rows={2} value={m.excludePatterns.join("\n")} disabled={disabled} onChange={e => setMatch({ excludePatterns: linesToList(e.target.value) })} className={`${input} font-mono`} data-testid={`input-policy-unless-${id}`} /></label>
      </div>
      <div className="flex flex-wrap gap-3">
        {([["requireFullTime", "Requires full-time"], ["requireOnCampus", "Requires on-campus"], ["requireInternationalFee", "Requires international fee"]] as const).map(([k, label]) => (
          <label key={k} className="inline-flex items-center gap-1">
            <input type="checkbox" checked={m[k]} disabled={disabled} onChange={e => setMatch({ [k]: e.target.checked })} data-testid={`toggle-policy-${k}-${id}`} />{label}
          </label>
        ))}
      </div>
    </li>
  );
}

export function AssistantPolicyEditor() {
  const [state, setState] = useState<PolicyState | null>(null);
  const [rules, setRules] = useState<PolicyRule[]>([]);
  const [summary, setSummary] = useState("");
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [preview, setPreview] = useState<{ mode: PreviewMode; data: PolicyPreview } | null>(null);
  const [reload, setReload] = useState(0);

  const hydrate = (s: PolicyState) => {
    setState(s);
    setRules(Array.isArray(s.rules) ? s.rules : []);
    setSummary("");
    setPreview(null);
  };

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError("");
    fetch(POLICY_BASE, { credentials: "include" })
      .then(async res => {
        if (!res.ok) throw new Error(await getFetchErrorMessage(res));
        const data = await readResponseJson<PolicyState>(res);
        if (!cancelled && data) hydrate(data);
      })
      .catch(err => { if (!cancelled) setError(err instanceof Error ? err.message : String(err)); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [reload]);

  // Every change invalidates any preview.
  const edit = (next: PolicyRule[]) => { setRules(next); setPreview(null); setNotice(""); };
  const updateRule = (i: number, r: PolicyRule) => edit(rules.map((x, j) => (j === i ? r : x)));

  const run = async (fn: () => Promise<void>) => {
    setBusy(true); setError(""); setNotice("");
    try { await fn(); } catch (err) { setError(err instanceof Error ? err.message : String(err)); } finally { setBusy(false); }
  };

  const doPreview = (mode: PreviewMode, previewRules: PolicyRule[], previewSummary: string) => run(async () => {
    if (!state) return;
    const data = await post<PolicyPreview>("/preview", { baseVersion: state.version, rules: previewRules, summary: previewSummary });
    setPreview({ mode, data });
  });

  const apply = () => run(async () => {
    if (!state || !preview) return;
    const p = preview;
    const body = { baseVersion: state.version, summary: summary.trim(), previewDigest: p.data.digest };
    let next: PolicyState;
    if (p.mode.kind === "rollback") {
      next = await post<PolicyState>("/rollback", { ...body, targetVersion: p.mode.targetVersion, summary: summary.trim() || `Rollback to v${p.mode.targetVersion}` });
    } else {
      next = await post<PolicyState>(p.mode.kind === "revalidate" ? "/revalidate" : "/apply", { ...body, rules });
    }
    hydrate(next);
    const impact = next.impact;
    setNotice(`${p.mode.kind === "rollback" ? "Rolled back" : p.mode.kind === "revalidate" ? "Revalidated" : "Applied"} policy, now v${next.version}.`
      + (impact ? ` ${impact.changed} of ${impact.total} courses changed; ${impact.protectedCount} published courses untouched.` : ""));
  });

  const dirty = !!state && JSON.stringify(rules) !== JSON.stringify(state.rules);
  const rows = preview ? transitionRows(preview.data.transitions) : [];
  const modeLabel = preview?.mode.kind === "rollback" ? `rollback to v${preview.mode.targetVersion}` : preview?.mode.kind === "revalidate" ? "revalidation of current rules" : "rule edits";

  return (
    <section className="space-y-3 py-2 text-[12px] text-slate-800" data-testid="assistant-policy-editor">
      <div className="flex items-center justify-between gap-2">
        <span className="inline-flex items-center gap-1.5 font-semibold text-slate-900">
          <Scale className="h-3.5 w-3.5 text-teal-700" aria-hidden />
          Fleet eligibility policy {state ? `(v${state.version})` : ""}
        </span>
        {loading && <Loader2 className="h-3.5 w-3.5 animate-spin text-slate-400" data-testid="policy-loading" />}
      </div>
      <p className="text-[11px] text-slate-500">
        Plain-English rules applied across every university. Preview the impact before applying. Published courses are protected and never changed, and rows without a current verification stay as they are. Include rules are for reference and do not override safety checks. Built-in workplace, UK-registration and online-only checks still apply when a rule is off.
      </p>
      {state?.summary && <p className="text-[11px] text-slate-600" data-testid="text-policy-summary">{state.summary}</p>}

      {error && (
        <p role="alert" className="flex items-center justify-between gap-2 rounded-md border border-red-200 bg-red-50 px-2.5 py-1.5 text-red-800" data-testid="policy-editor-error">
          <span>{error}</span>
          {!state && <Button type="button" size="sm" variant="ghost" className="h-6 px-2 text-[11px]" onClick={() => setReload(n => n + 1)} data-testid="button-policy-retry">Retry</Button>}
        </p>
      )}
      {notice && <p role="status" className="rounded-md border border-teal-200 bg-teal-50 px-2.5 py-1.5 text-teal-900" data-testid="policy-editor-notice">{notice}</p>}

      {loading && !state && (
        <div className="space-y-2" aria-hidden><div className="h-16 animate-pulse rounded-lg bg-slate-100" /><div className="h-16 animate-pulse rounded-lg bg-slate-100" /></div>
      )}

      {state && (
        <>
          {rules.length === 0 && <p className="rounded-lg border border-dashed border-slate-300 px-3 py-3 text-center text-slate-500" data-testid="policy-empty">No eligibility rules yet. Add one to start.</p>}
          <ul className="space-y-2">
            {rules.map((r, i) => (
              <RuleEditor key={r.id} rule={r} disabled={busy} onChange={nr => updateRule(i, nr)} onDelete={() => edit(rules.filter((_, j) => j !== i))} />
            ))}
          </ul>
          <div className="flex flex-wrap items-center gap-2">
            <Button type="button" size="sm" variant="outline" className="h-7 text-[11.5px]" disabled={busy} onClick={() => edit([...rules, newRule()])} data-testid="button-policy-add">
              <Plus className="mr-1 h-3 w-3" />Add rule
            </Button>
            <Button type="button" size="sm" variant="outline" className="h-7 text-[11.5px]" disabled={busy || !dirty}
              onClick={() => void doPreview({ kind: "edit" }, rules, summary.trim())} data-testid="button-policy-preview">
              {busy && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}Preview impact
            </Button>
            <Button type="button" size="sm" variant="ghost" className="h-7 text-[11.5px]" disabled={busy || dirty}
              onClick={() => void doPreview({ kind: "revalidate" }, state.rules, summary.trim())} data-testid="button-policy-revalidate-preview">
              <RefreshCw className="mr-1 h-3 w-3" />Preview revalidation
            </Button>
            {dirty && <Button type="button" size="sm" variant="ghost" className="h-7 text-[11.5px]" disabled={busy} onClick={() => edit(state.rules)} data-testid="button-policy-discard">Discard edits</Button>}
          </div>
          <label className="block">
            <span className="font-medium text-slate-700">Change summary</span>
            <input value={summary} onChange={e => { setSummary(e.target.value); setPreview(null); }} disabled={busy}
              placeholder="What changed and why" className="mt-0.5 block w-full rounded border border-slate-200 bg-white px-2 py-1 text-[11.5px]" data-testid="input-policy-summary" />
          </label>

          {preview ? (
            <div className="space-y-2 rounded-lg border border-teal-300 bg-teal-50/70 p-2.5" data-testid="policy-preview-result">
              <div className="flex items-center gap-1.5 font-semibold"><CheckCircle2 className="h-4 w-4 text-teal-700" />Preview of {modeLabel}</div>
              <div className="grid grid-cols-3 gap-2 rounded bg-white/80 p-2 text-[11px]">
                <p>Evaluated <strong className="block font-mono text-[13px]" data-testid="text-policy-total">{preview.data.total}</strong></p>
                <p>Would change <strong className="block font-mono text-[13px]" data-testid="text-policy-changed">{preview.data.changed}</strong></p>
                <p className="inline-flex flex-col"><span className="inline-flex items-center gap-1"><ShieldCheck className="h-3 w-3" />Protected, untouched</span>
                  <strong className="font-mono text-[13px]" data-testid="text-policy-protected">{preview.data.protectedCount}</strong></p>
              </div>
              {rows.length > 0 && (
                <ul className="space-y-0.5 rounded bg-white/80 p-2 font-mono text-[10.5px]" data-testid="policy-transitions">
                  {rows.map((r, i) => <li key={i} className="flex justify-between gap-2"><span>{r.label}</span><span>{r.count}</span></li>)}
                </ul>
              )}
              <Button type="button" size="sm" className="h-7 text-[11.5px]" disabled={busy} onClick={() => void apply()} data-testid="button-policy-apply">
                {preview.mode.kind === "rollback" ? "Confirm rollback" : preview.mode.kind === "revalidate" ? "Revalidate now" : "Apply previewed policy"}
              </Button>
            </div>
          ) : dirty ? <p className="text-[11px] text-amber-800" data-testid="policy-preview-required">Preview required before applying these edits.</p> : null}

          {state.history.length > 0 && (
            <div className="space-y-1 rounded-lg border border-slate-200 bg-white p-2" data-testid="policy-version-history">
              <p className="inline-flex items-center gap-1 text-[11px] font-semibold text-slate-700"><History className="h-3 w-3" aria-hidden /> Version history</p>
              <ul className="space-y-1">
                {state.history.slice(0, 8).map(h => (
                  <li key={h.version} className="flex items-center justify-between gap-2 border-t border-slate-100 pt-1 first:border-t-0">
                    <span className="min-w-0 truncate text-[11px]"><strong className="font-mono">v{h.version}</strong> · {h.summary || "Policy change"}</span>
                    <Button type="button" size="sm" variant="ghost" className="h-6 px-2 text-[11px]"
                      disabled={busy || h.version === state.version || !Array.isArray(h.rules)}
                      onClick={() => { setRules(state.rules); void doPreview({ kind: "rollback", targetVersion: h.version }, h.rules ?? [], `Rollback to v${h.version}`); }}
                      data-testid={`button-policy-rollback-${h.version}`}>
                      <RotateCcw className="mr-1 h-3 w-3" />Preview rollback
                    </Button>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </>
      )}
    </section>
  );
}

/** Collapsible wrapper; the editor only mounts (and fetches) once opened. */
export function AssistantPolicyControls() {
  const [open, setOpen] = useState(false);
  return (
    <details className="rounded-lg border border-slate-200 bg-white/80 px-3" data-testid="assistant-policy-controls"
      onToggle={e => setOpen((e.currentTarget as HTMLDetailsElement).open)}>
      <summary className="cursor-pointer select-none py-1.5 font-medium text-slate-700 hover:text-teal-900">Eligibility policy (fleet-wide, preview first)</summary>
      {open && <AssistantPolicyEditor />}
    </details>
  );
}
