import { parseGraphJsonText } from "../../domain";
import type { GraphDraft } from "../../contracts";

interface JsonDraftPaneProps {
  jsonText: string;
  jsonError: string | null;
  onChangeText: (text: string) => void;
  onValidGraph: (graph: GraphDraft) => void;
  onError: (err: string | null) => void;
}

export function JsonDraftPane({
  jsonText,
  jsonError,
  onChangeText,
  onValidGraph,
  onError,
}: JsonDraftPaneProps) {
  return (
    <div className="flex flex-1 flex-col overflow-hidden p-4">
      <div className="mb-2 flex items-center justify-between">
        <span className="font-mono text-xs text-muted-foreground">
          lumora.graph@1 raw JSON Draft (two-way synced)
        </span>
        {jsonError ? (
          <span role="alert" className="font-mono text-xs text-rose-400">
            {jsonError}
          </span>
        ) : (
          <span className="font-mono text-xs text-emerald-400">Schema valid</span>
        )}
      </div>
      <textarea
        aria-label="lumora.graph@1 JSON Draft Editor"
        data-testid="json-draft-editor"
        value={jsonText}
        onChange={(e) => {
          const raw = e.target.value;
          onChangeText(raw);
          const parsed = parseGraphJsonText(raw);
          if (parsed.ok) {
            onValidGraph(parsed.graph);
            onError(null);
          } else {
            onError(parsed.error);
          }
        }}
        className="flex-1 resize-none rounded border border-border bg-surface p-3 font-mono text-xs text-foreground focus:border-primary focus:outline-none"
      />
    </div>
  );
}
