import { useMemo, useState } from "react";
import { Activity, CheckCircle2, Plus, Save, Trash2, XCircle } from "lucide-react";
import type { JsonObject, ProbeResult, ResourceDescriptor, ResourceView } from "../../contracts";
import {
  buildDefaultConfigFromSchema,
  formatLatencyMs,
  prepareConfigForSave,
} from "../../domain";
import { useControlPlane } from "../shared/ControlPlaneContext";
import { SchemaConfigForm } from "../shared/SchemaConfigForm";
import { TrustTierBadge } from "../shared/badges";

interface ResourcesTabProps {
  resourceTypes: ResourceDescriptor[];
  resources: ResourceView[];
  onRefresh: () => Promise<void>;
}

export function ResourcesTab({ resourceTypes, resources, onRefresh }: ResourcesTabProps) {
  const { client } = useControlPlane();
  const [editingId, setEditingId] = useState<string | null>(null);
  const [selectedTypeKey, setSelectedTypeKey] = useState<string>(resourceTypes[0]?.key ?? "");
  const [name, setName] = useState("");
  const [config, setConfig] = useState<JsonObject>(() =>
    resourceTypes[0] ? buildDefaultConfigFromSchema(resourceTypes[0].config_schema) : {},
  );
  const [probing, setProbing] = useState(false);
  const [probeResult, setProbeResult] = useState<ProbeResult | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const activeDesc = useMemo(
    () => resourceTypes.find((t) => t.key === selectedTypeKey) ?? resourceTypes[0] ?? null,
    [resourceTypes, selectedTypeKey],
  );
  const editingResource = useMemo(
    () => (editingId ? resources.find((r) => r.resource_id === editingId) ?? null : null),
    [editingId, resources],
  );

  const startCreate = (typeKey: string): void => {
    const desc = resourceTypes.find((t) => t.key === typeKey);
    setEditingId(null);
    setSelectedTypeKey(typeKey);
    setName("");
    setConfig(desc ? buildDefaultConfigFromSchema(desc.config_schema) : {});
    setProbeResult(null);
    setError(null);
  };

  const startEdit = (res: ResourceView): void => {
    setEditingId(res.resource_id);
    setSelectedTypeKey(res.type_key);
    setName(res.name);
    setConfig({ ...res.config });
    setProbeResult(null);
    setError(null);
  };

  const handleSave = async (): Promise<void> => {
    if (!activeDesc) return;
    if (!name.trim()) {
      setError("Resource name is required");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const prepared = prepareConfigForSave(
        activeDesc.config_schema,
        config,
        editingResource?.config,
      );
      if (editingResource) {
        const updated = await client.updateResource(editingResource.resource_id, {
          name: name.trim(),
          config: prepared,
          expected_version: editingResource.version,
        });
        setConfig({ ...updated.config });
      } else {
        const created = await client.createResource({
          type: activeDesc.key,
          name: name.trim(),
          config: prepared,
        });
        setEditingId(created.resource_id);
        setConfig({ ...created.config });
      }
      await onRefresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save resource");
    } finally {
      setSaving(false);
    }
  };

  const handleProbe = async (): Promise<void> => {
    if (!activeDesc) return;
    setProbing(true);
    setError(null);
    try {
      const result = editingResource
        ? await client.probeResourceSaved(editingResource.resource_id)
        : await client.probeResourceInline({
            type: activeDesc.key,
            config: prepareConfigForSave(activeDesc.config_schema, config),
          });
      setProbeResult(result);
    } catch (err) {
      setProbeResult({
        status: "failed",
        message: err instanceof Error ? err.message : "Probe failed",
        latency_ms: null,
        details: {},
      });
    } finally {
      setProbing(false);
    }
  };

  return (
    <div className="grid grid-cols-1 gap-5 lg:grid-cols-[1fr_400px]">
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="font-mono text-[11px] uppercase tracking-wider text-muted-foreground">
            Saved Resources ({resources.length})
          </h3>
          <button
            type="button"
            data-testid="new-resource-btn"
            onClick={() => startCreate(resourceTypes[0]?.key ?? "")}
            className="inline-flex items-center gap-1 rounded border border-border px-2.5 py-1 text-xs text-foreground hover:bg-accent"
          >
            <Plus className="h-3.5 w-3.5" />
            New Resource
          </button>
        </div>

        <div className="divide-y divide-border rounded border border-border bg-surface">
          {resources.length === 0 ? (
            <p className="p-4 text-xs text-muted-foreground">
              No saved Resources yet. Create one using the schema-driven form on the right.
            </p>
          ) : (
            resources.map((res) => {
              const desc = resourceTypes.find((t) => t.key === res.type_key);
              return (
                <div
                  key={res.resource_id}
                  data-testid={`resource-row-${res.name}`}
                  className={`flex items-center justify-between gap-3 px-3.5 py-2.5 ${
                    editingId === res.resource_id ? "bg-primary/10" : ""
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => startEdit(res)}
                    className="min-w-0 flex-1 text-left"
                  >
                    <div className="flex items-center gap-2">
                      <span className="text-xs font-medium text-foreground">{res.name}</span>
                      <span className="font-mono text-[10px] text-muted-foreground">
                        v{res.version}
                      </span>
                      {res.has_secrets && (
                        <span className="rounded border border-amber-500/30 bg-amber-500/10 px-1 py-0.5 font-mono text-[9px] text-amber-300">
                          sealed
                        </span>
                      )}
                    </div>
                    <div className="font-mono text-[11px] text-muted-foreground">
                      {res.type_key} · provides {(desc?.provides ?? []).join(", ") || "—"}
                    </div>
                  </button>
                  <button
                    type="button"
                    aria-label={`Delete resource ${res.name}`}
                    onClick={async () => {
                      await client.deleteResource(res.resource_id, res.version);
                      if (editingId === res.resource_id) startCreate(resourceTypes[0]?.key ?? "");
                      await onRefresh();
                    }}
                    className="rounded p-1.5 text-muted-foreground hover:bg-rose-500/10 hover:text-rose-400"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              );
            })
          )}
        </div>
      </div>

      <section
        aria-label="Resource Editor"
        className="space-y-4 rounded border border-border bg-surface p-4"
      >
        <div className="flex items-center justify-between border-b border-border pb-2.5">
          <div>
            <h3 className="text-xs font-semibold text-foreground">
              {editingResource ? `Edit ${editingResource.name}` : "Create Resource"}
            </h3>
            {activeDesc && (
              <div className="mt-1 flex items-center gap-1.5">
                <span className="font-mono text-[10px] text-sky-400">
                  provides {activeDesc.provides.join(", ")}
                </span>
                <TrustTierBadge tier={activeDesc.trust_tier} />
              </div>
            )}
          </div>
        </div>

        <div className="space-y-3">
          <div className="space-y-1">
            <label htmlFor="res-type-select" className="text-[11px] font-medium text-foreground">
              Resource Type
            </label>
            <select
              id="res-type-select"
              disabled={Boolean(editingResource)}
              value={selectedTypeKey}
              onChange={(e) => startCreate(e.target.value)}
              className="w-full rounded border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground"
            >
              {resourceTypes.map((desc) => (
                <option key={desc.key} value={desc.key}>
                  {desc.title || desc.key} ({desc.key})
                </option>
              ))}
            </select>
          </div>

          <div className="space-y-1">
            <label htmlFor="res-name-input" className="text-[11px] font-medium text-foreground">
              Name
            </label>
            <input
              id="res-name-input"
              type="text"
              placeholder="e.g. Primary OpenAI"
              value={name}
              onChange={(e) => setName(e.target.value)}
              className="w-full rounded border border-border bg-background px-2.5 py-1.5 text-xs text-foreground focus:border-primary focus:outline-none"
            />
          </div>

          {activeDesc && (
            <SchemaConfigForm
              schema={activeDesc.config_schema}
              value={config}
              onChange={setConfig}
              idPrefix="resource-cfg"
            />
          )}
        </div>

        {error && (
          <div role="alert" className="rounded border border-rose-500/40 bg-rose-500/10 p-2 text-xs text-rose-300">
            {error}
          </div>
        )}

        {probeResult && (
          <div
            data-testid="probe-result-card"
            role="status"
            className={`space-y-1 rounded border p-2.5 font-mono text-[11px] ${
              probeResult.status === "ok"
                ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
                : probeResult.status === "degraded"
                  ? "border-amber-500/40 bg-amber-500/10 text-amber-300"
                  : "border-rose-500/40 bg-rose-500/10 text-rose-300"
            }`}
          >
            <div className="flex items-center justify-between">
              <span className="inline-flex items-center gap-1 uppercase font-semibold">
                {probeResult.status === "ok" ? (
                  <CheckCircle2 className="h-3.5 w-3.5" />
                ) : (
                  <XCircle className="h-3.5 w-3.5" />
                )}
                probe: {probeResult.status}
              </span>
              <span>{formatLatencyMs(probeResult.latency_ms)}</span>
            </div>
            {probeResult.message && <div>{probeResult.message}</div>}
          </div>
        )}

        <div className="flex items-center justify-between gap-2 border-t border-border pt-3">
          <button
            type="button"
            data-testid="probe-resource-btn"
            disabled={probing || !activeDesc?.supports_probe}
            onClick={() => void handleProbe()}
            title={activeDesc?.supports_probe ? "Run Resource .probe()" : "This resource type does not implement .probe()"}
            className="inline-flex items-center gap-1.5 rounded border border-border px-2.5 py-1.5 text-xs text-foreground hover:bg-accent disabled:opacity-40"
          >
            <Activity className="h-3.5 w-3.5 text-sky-400" />
            {probing ? "Testing…" : "Test Connection"}
          </button>

          <button
            type="button"
            data-testid="save-resource-btn"
            disabled={saving || !activeDesc}
            onClick={() => void handleSave()}
            className="inline-flex items-center gap-1.5 rounded bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50"
          >
            <Save className="h-3.5 w-3.5" />
            {saving ? "Saving…" : editingResource ? "Update" : "Create"}
          </button>
        </div>
      </section>
    </div>
  );
}
