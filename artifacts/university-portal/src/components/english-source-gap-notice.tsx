import { ExternalLink } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { EnglishSourceGap } from "@/utils/english-source-gap";

/** Why repair could not verify this course's English, and what a reviewer can do. */
export function EnglishSourceGapNotice({ gap, courseId, onEdit, onReport }: {
  gap: EnglishSourceGap;
  courseId: number;
  onEdit?: () => void;
  onReport?: () => void;
}) {
  return (
    <div role="note" className="mt-1 rounded border border-amber-300 bg-amber-50 p-2 text-xs text-amber-900"
      data-testid={`english-source-gap-${courseId}`}>
      <p className="font-semibold" data-testid={`english-source-gap-label-${courseId}`}>{gap.category === "alternatives_not_published" ? "Alternative English scores need review" : "English not verified"}: {gap.label}</p>
      <p>{gap.message}</p>
      {gap.checkedUrl ? (
        <a href={gap.checkedUrl} target="_blank" rel="noopener noreferrer"
          className="inline-flex items-center gap-1 break-all text-blue-700 underline hover:text-blue-900"
          data-testid={`english-source-gap-url-${courseId}`}>
          Official page checked <ExternalLink className="h-3 w-3 flex-shrink-0" />
        </a>
      ) : <p>No official page could be recorded for this check.</p>}
      {(onEdit || onReport) && (
        <div className="mt-1 flex flex-wrap gap-2">
          {onEdit && (
            <Button type="button" variant="outline" size="sm" className="h-6 px-2 text-xs"
              data-testid={`english-source-gap-edit-${courseId}`} onClick={onEdit}>Enter English values</Button>
          )}
          {onReport && (
            <Button type="button" variant="outline" size="sm" className="h-6 px-2 text-xs"
              data-testid={`english-source-gap-report-${courseId}`} onClick={onReport}>Request with official URL</Button>
          )}
        </div>
      )}
    </div>
  );
}
