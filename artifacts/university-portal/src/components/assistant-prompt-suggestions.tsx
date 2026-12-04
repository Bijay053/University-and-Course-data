import { useCallback, useEffect, useState } from "react";
import { Bookmark, X } from "lucide-react";

/** Ready-made prompts the assistant handles directly. */
export const BUILT_IN_PROMPTS = [
  "remove online only courses from pending courses list",
  "remove Part time only courses from pending courses list",
  "remove Distance learning, Blended learning from Course Location",
  "Which courses from the official catalogue appear to be missing from this scrape?",
  "Why are international fees blank for some postgraduate courses?",
  "Check IELTS overall and band scores against the official English requirements page.",
];

const MAX_SAVED = 50;
const storageKey = (identity: string) => `assistant_saved_prompts:${identity}`;

function readSaved(identity: string | null): string[] {
  if (!identity) return [];
  try {
    const parsed = JSON.parse(localStorage.getItem(storageKey(identity)) ?? "[]");
    return Array.isArray(parsed) ? parsed.filter((p): p is string => typeof p === "string" && !!p.trim()) : [];
  } catch {
    return [];
  }
}

/** Saved prompts belong to the signed-in staff member in this browser. */
export function useSavedPrompts(identity: string | null) {
  const [state, setState] = useState<{ identity: string | null; prompts: string[] }>(
    () => ({ identity, prompts: readSaved(identity) }));
  const prompts = state.identity === identity ? state.prompts : readSaved(identity);
  useEffect(() => {
    if (state.identity !== identity) setState({ identity, prompts: readSaved(identity) });
  }, [identity, state.identity]);
  const write = useCallback((next: string[]) => {
    if (!identity) return;
    localStorage.setItem(storageKey(identity), JSON.stringify(next));
    setState({ identity, prompts: next });
  }, [identity]);
  const save = useCallback((text: string) => {
    const clean = text.trim();
    if (!clean) return false;
    const current = readSaved(identity);
    if (current.some(p => p.toLowerCase() === clean.toLowerCase())) return false;
    write([clean, ...current].slice(0, MAX_SAVED));
    return true;
  }, [identity, write]);
  const remove = useCallback((text: string) => write(readSaved(identity).filter(p => p !== text)), [identity, write]);
  return { prompts, save, remove };
}

/** Finds an "@query" token that ends at the caret (start of text or after whitespace). */
export function mentionAt(text: string, caret: number): { start: number; query: string } | null {
  const before = text.slice(0, caret);
  const match = /(^|\s)@([^@\n]{0,80})$/.exec(before);
  if (!match) return null;
  return { start: before.length - match[2].length - 1, query: match[2] };
}

export function filterSuggestions(saved: string[], query: string) {
  const q = query.trim().toLowerCase();
  const items = [
    ...saved.map(text => ({ text, saved: true })),
    ...BUILT_IN_PROMPTS.filter(b => !saved.some(s => s.toLowerCase() === b.toLowerCase()))
      .map(text => ({ text, saved: false })),
  ];
  return q ? items.filter(i => i.text.toLowerCase().includes(q)) : items;
}

export function PromptSuggestionList({ items, active, onPick, onRemove, onHover }: {
  items: { text: string; saved: boolean }[];
  active: number;
  onPick: (text: string) => void;
  onRemove: (text: string) => void;
  onHover: (index: number) => void;
}) {
  return (
    <div role="listbox" aria-label="Prompt suggestions" data-testid="assistant-prompt-suggestions"
      className="absolute bottom-full left-0 right-0 z-20 mb-2 max-h-72 overflow-y-auto rounded-xl border border-slate-200 bg-white p-1 shadow-lg">
      {items.length === 0 ? (
        <p className="px-3 py-2 text-[12px] text-slate-500">No matching prompts. Type a prompt and use the bookmark button to save it.</p>
      ) : items.map((item, i) => (
        <div key={`${item.saved}-${item.text}`} role="option" aria-selected={i === active}
          onMouseEnter={() => onHover(i)}
          onMouseDown={e => { e.preventDefault(); onPick(item.text); }}
          className={`group flex cursor-pointer items-start gap-2 rounded-lg px-3 py-2 text-[12.5px] text-slate-800 ${i === active ? "bg-teal-50" : ""}`}
          data-testid={`suggestion-${i}`}>
          {item.saved && <Bookmark className="mt-0.5 h-3.5 w-3.5 shrink-0 text-teal-700" aria-label="Saved" />}
          <span className="flex-1">{item.text}</span>
          {item.saved && (
            <button type="button" aria-label={`Delete saved prompt: ${item.text}`}
              onMouseDown={e => { e.preventDefault(); e.stopPropagation(); onRemove(item.text); }}
              className="rounded p-0.5 text-slate-400 hover:bg-slate-100 hover:text-red-700"
              data-testid={`button-delete-saved-prompt-${i}`}>
              <X className="h-3.5 w-3.5" aria-hidden />
            </button>
          )}
        </div>
      ))}
    </div>
  );
}
