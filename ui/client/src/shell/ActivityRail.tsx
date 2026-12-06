import { Command, GitBranch, Inbox, Layers, Moon, Sun, Zap } from "lucide-react";
import type { SurfaceKey } from "../features/palette/CommandPalette";

interface ActivityRailProps {
  activeSurface: SurfaceKey;
  inboxCount: number;
  dark: boolean;
  onSelectSurface: (surface: SurfaceKey) => void;
  onOpenPalette: () => void;
  onToggleTheme: () => void;
}

export function ActivityRail({
  activeSurface,
  inboxCount,
  dark,
  onSelectSurface,
  onOpenPalette,
  onToggleTheme,
}: ActivityRailProps) {
  const items: Array<{ key: SurfaceKey; label: string; Icon: typeof GitBranch; badge?: number }> = [
    { key: "studio", label: "Studio & Live Runs", Icon: GitBranch },
    { key: "inbox", label: "Action Inbox", Icon: Inbox, badge: inboxCount },
    { key: "library", label: "Library", Icon: Layers },
    { key: "triggers", label: "Triggers", Icon: Zap },
  ];

  return (
    <nav
      aria-label="Primary Navigation"
      className="flex w-13 shrink-0 flex-col items-center justify-between border-r border-border bg-surface py-2.5"
    >
      <div className="flex flex-col items-center gap-1.5">
        <div
          className="mb-2 flex h-8 w-8 items-center justify-center rounded border border-primary/40 bg-primary/15 font-mono text-xs font-semibold text-primary"
          title="Lumora v4 Developer Cockpit Studio"
        >
          L4
        </div>

        {items.map(({ key, label, Icon, badge }) => (
          <button
            key={key}
            type="button"
            aria-label={label}
            aria-current={activeSurface === key ? "page" : undefined}
            title={label}
            data-testid={`rail-${key}`}
            onClick={() => onSelectSurface(key)}
            className={`relative flex h-9 w-9 items-center justify-center rounded transition-colors ${
              activeSurface === key
                ? "bg-primary/20 text-primary"
                : "text-muted-foreground hover:bg-accent hover:text-foreground"
            }`}
          >
            <Icon className="h-4 w-4" />
            {badge !== undefined && badge > 0 && (
              <span
                data-testid="rail-inbox-badge"
                className="absolute -right-0.5 -top-0.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-amber-500 px-1 font-mono text-[9px] font-semibold text-zinc-950"
              >
                {badge > 9 ? "9+" : badge}
              </span>
            )}
          </button>
        ))}
      </div>

      <div className="flex flex-col items-center gap-1.5">
        <button
          type="button"
          aria-label="Open Command Palette"
          title="Command Palette (Cmd+K)"
          data-testid="rail-cmdk"
          onClick={onOpenPalette}
          className="flex h-9 w-9 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground"
        >
          <Command className="h-4 w-4" />
        </button>
        <button
          type="button"
          aria-label={dark ? "Switch to Light Theme" : "Switch to Dark Theme"}
          title={dark ? "Light Theme" : "Dark Theme"}
          onClick={onToggleTheme}
          className="flex h-9 w-9 items-center justify-center rounded text-muted-foreground hover:bg-accent hover:text-foreground"
        >
          {dark ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
        </button>
      </div>
    </nav>
  );
}
