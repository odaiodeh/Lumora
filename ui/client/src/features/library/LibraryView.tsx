import { Box, Cpu, KeyRound, Layers } from "lucide-react";
import type {
  CallableDescriptor,
  ConnectionView,
  OAuthAppView,
  OperationDescriptor,
  ProgramDraft,
  ResourceDescriptor,
  ResourceView,
} from "../../contracts";
import { ConnectionsTab } from "./ConnectionsTab";
import { OperationsTab } from "./OperationsTab";
import { ProgramsTab } from "./ProgramsTab";
import { ResourcesTab } from "./ResourcesTab";

export type LibraryTabKey = "programs" | "operations" | "resources" | "connections";

interface LibraryViewProps {
  activeTab: LibraryTabKey;
  onTabChange: (tab: LibraryTabKey) => void;
  programs: ProgramDraft[];
  callables: CallableDescriptor[];
  operations: OperationDescriptor[];
  resourceTypes: ResourceDescriptor[];
  resources: ResourceView[];
  oauthApps: OAuthAppView[];
  connections: ConnectionView[];
  onOpenInStudio: (programId: string) => void;
  onLaunchedExecution: (programId: string, executionId: string) => void;
  onRefreshAll: () => Promise<void>;
}

export function LibraryView({
  activeTab,
  onTabChange,
  programs,
  callables,
  operations,
  resourceTypes,
  resources,
  oauthApps,
  connections,
  onOpenInStudio,
  onLaunchedExecution,
  onRefreshAll,
}: LibraryViewProps) {
  const tabs: Array<{ key: LibraryTabKey; label: string; count: number; Icon: typeof Layers }> = [
    { key: "programs", label: "Programs", count: programs.length, Icon: Layers },
    { key: "operations", label: "Operations", count: operations.length, Icon: Cpu },
    { key: "resources", label: "Resources", count: resources.length, Icon: Box },
    { key: "connections", label: "My Connections", count: connections.length, Icon: KeyRound },
  ];

  return (
    <div className="flex h-full flex-col overflow-hidden bg-background">
      <header className="flex h-12 shrink-0 items-center justify-between border-b border-border bg-surface px-4">
        <div role="tablist" aria-label="Library Sections" className="flex items-center gap-1">
          {tabs.map(({ key, label, count, Icon }) => (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={activeTab === key}
              data-testid={`library-tab-${key}`}
              onClick={() => onTabChange(key)}
              className={`inline-flex items-center gap-1.5 rounded px-2.5 py-1.5 text-xs font-medium transition-colors ${
                activeTab === key
                  ? "bg-primary/20 text-primary"
                  : "text-muted-foreground hover:bg-accent hover:text-foreground"
              }`}
            >
              <Icon className="h-3.5 w-3.5" />
              {label}
              <span className="font-mono text-[10px] opacity-75">{count}</span>
            </button>
          ))}
        </div>
      </header>

      <div className="flex-1 overflow-y-auto p-5">
        {activeTab === "programs" && (
          <ProgramsTab
            programs={programs}
            callables={callables}
            onOpenInStudio={onOpenInStudio}
            onLaunchedExecution={onLaunchedExecution}
            onRefresh={onRefreshAll}
          />
        )}
        {activeTab === "operations" && <OperationsTab operations={operations} />}
        {activeTab === "resources" && (
          <ResourcesTab
            resourceTypes={resourceTypes}
            resources={resources}
            onRefresh={onRefreshAll}
          />
        )}
        {activeTab === "connections" && (
          <ConnectionsTab
            oauthApps={oauthApps}
            connections={connections}
            onRefresh={onRefreshAll}
          />
        )}
      </div>
    </div>
  );
}
