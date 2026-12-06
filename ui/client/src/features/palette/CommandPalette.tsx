import { Command } from "cmdk";
import { GitBranch, Inbox, Layers, Radio, Search, Zap } from "lucide-react";
import type { AdmissionSummary, ProgramDraft } from "../../contracts";
import type { LibraryTabKey } from "../library/LibraryView";
import type { StudioMode } from "../studio/StudioToolbar";

export type SurfaceKey = "studio" | "inbox" | "library" | "triggers";

interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
  programs: ProgramDraft[];
  admissions: AdmissionSummary[];
  onNavigateSurface: (surface: SurfaceKey) => void;
  onSelectLibraryTab: (tab: LibraryTabKey) => void;
  onOpenProgram: (programId: string, mode?: StudioMode) => void;
  onOpenExecution: (programId: string, executionId: string) => void;
}

const ITEM_CLS =
  "flex cursor-pointer items-center gap-2 rounded px-2.5 py-2 text-xs text-foreground aria-selected:bg-primary/20 aria-selected:text-primary";

export function CommandPalette({
  open,
  onClose,
  programs,
  admissions,
  onNavigateSurface,
  onSelectLibraryTab,
  onOpenProgram,
  onOpenExecution,
}: CommandPaletteProps) {
  if (!open) return null;

  const run = (fn: () => void): void => {
    fn();
    onClose();
  };

  return (
    <div
      role="dialog"
      aria-label="Command Palette"
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/65 pt-24 backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        className="w-full max-w-lg overflow-hidden rounded-md border border-border bg-popover shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <Command label="Lumora Command Palette">
          <div className="flex items-center gap-2 border-b border-border px-3 py-2.5">
            <Search className="h-4 w-4 text-muted-foreground" />
            <Command.Input
              autoFocus
              placeholder="Jump to Program, Live Run, Library tab, or Studio mode…"
              className="w-full bg-transparent text-xs text-foreground placeholder:text-muted-foreground focus:outline-none"
            />
            <kbd className="rounded border border-border px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground">
              ESC
            </kbd>
          </div>
          <Command.List className="max-h-80 overflow-y-auto p-1.5">
            <Command.Empty className="py-6 text-center text-xs text-muted-foreground">
              No matching commands.
            </Command.Empty>

            <Command.Group heading="Surfaces" className="px-1 py-1 text-[10px] font-mono uppercase text-muted-foreground">
              <Command.Item className={ITEM_CLS} onSelect={() => run(() => onNavigateSurface("studio"))}>
                <GitBranch className="h-3.5 w-3.5" />
                Studio & Live Runs
              </Command.Item>
              <Command.Item className={ITEM_CLS} onSelect={() => run(() => onNavigateSurface("inbox"))}>
                <Inbox className="h-3.5 w-3.5" />
                Action Inbox (Approvals & Human Reviews)
              </Command.Item>
              <Command.Item
                className={ITEM_CLS}
                onSelect={() =>
                  run(() => {
                    onNavigateSurface("library");
                    onSelectLibraryTab("resources");
                  })
                }
              >
                <Layers className="h-3.5 w-3.5" />
                Library · Resources
              </Command.Item>
              <Command.Item
                className={ITEM_CLS}
                onSelect={() =>
                  run(() => {
                    onNavigateSurface("library");
                    onSelectLibraryTab("connections");
                  })
                }
              >
                <Layers className="h-3.5 w-3.5" />
                Library · My Connections (OAuth 3LO)
              </Command.Item>
              <Command.Item className={ITEM_CLS} onSelect={() => run(() => onNavigateSurface("triggers"))}>
                <Zap className="h-3.5 w-3.5" />
                Triggers & Subscriptions
              </Command.Item>
            </Command.Group>

            {programs.length > 0 && (
              <Command.Group heading="Programs" className="px-1 py-1 text-[10px] font-mono uppercase text-muted-foreground">
                {programs.map((prog) => (
                  <Command.Item
                    key={prog.program_id}
                    value={`${prog.name} ${prog.coordinator_key}`}
                    className={ITEM_CLS}
                    onSelect={() => run(() => onOpenProgram(prog.program_id, "design"))}
                  >
                    <GitBranch className="h-3.5 w-3.5 text-violet-300" />
                    <span>{prog.name}</span>
                    <span className="ml-auto font-mono text-[10px] text-muted-foreground">
                      {prog.latest_revision ? `@r${prog.latest_revision}` : "draft"}
                    </span>
                  </Command.Item>
                ))}
              </Command.Group>
            )}

            {admissions.length > 0 && (
              <Command.Group heading="Recent Live Runs" className="px-1 py-1 text-[10px] font-mono uppercase text-muted-foreground">
                {admissions.slice(0, 8).map((item) => (
                  <Command.Item
                    key={item.admission.execution_id}
                    value={`${item.admission.execution_id} ${item.status}`}
                    className={ITEM_CLS}
                    onSelect={() =>
                      run(() =>
                        onOpenExecution(item.admission.program_id, item.admission.execution_id),
                      )
                    }
                  >
                    <Radio className="h-3.5 w-3.5 text-sky-400" />
                    <span className="font-mono">{item.admission.execution_id}</span>
                    <span className="ml-auto font-mono text-[10px] text-muted-foreground">
                      {item.status}
                    </span>
                  </Command.Item>
                ))}
              </Command.Group>
            )}
          </Command.List>
        </Command>
      </div>
    </div>
  );
}
