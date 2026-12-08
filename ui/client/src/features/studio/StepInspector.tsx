import { useEffect, useState } from "react";
import { Sparkles, Trash2 } from "lucide-react";
import type {
  ApprovalPolicy,
  CallStep,
  CallableDescriptor,
  EffectiveShape,
  ExecutionApproval,
  ExecutionProfileSummary,
  GraphDraft,
  JsonObject,
  ProgramDraft,
  StepOccurrence,
} from "../../contracts";
import { mutateGraphDeleteStep, mutateGraphUpdateStep } from "../../domain";
import { EffectsBadge, MediationBadge } from "../shared/badges";
import { useControlPlane } from "../shared/ControlPlaneContext";
import { SchemaConfigForm } from "../shared/SchemaConfigForm";
import { LiveStepPanel } from "./LiveStepPanel";
import { StepEnvironmentSection } from "./StepEnvironmentSection";

interface StepInspectorProps {
  graph: GraphDraft;
  step: CallStep;
  callables: CallableDescriptor[];
  programs: ProgramDraft[];
  executionProfiles: ExecutionProfileSummary[];
  mode: "design" | "json" | "live";
  stepOccurrences: StepOccurrence[];
  stepApprovals: ExecutionApproval[];
  onChangeGraph: (next: GraphDraft) => void;
  onDeleteStep: (uid: string) => void;
  onResolveApproval: (
    approvalId: string,
    tokenId: string,
    approved: boolean,
    reason: string,
  ) => Promise<void>;
  onAdoptChildRevision?: (childProgramId: string, targetRevision: number) => Promise<void>;
}

const INPUT_CLS =
  "w-full rounded border border-border bg-background px-2 py-1 font-mono text-[11px] text-foreground focus:border-primary focus:outline-none";

export function StepInspector({
  graph,
  step,
  callables,
  programs,
  executionProfiles,
  mode,
  stepOccurrences,
  stepApprovals,
  onChangeGraph,
  onDeleteStep,
  onResolveApproval,
  onAdoptChildRevision,
}: StepInspectorProps) {
  const { client } = useControlPlane();
  const [shape, setShape] = useState<EffectiveShape | null>(null);
  const [shapeError, setShapeError] = useState<string | null>(null);
  const [mappingText, setMappingText] = useState(() =>
    JSON.stringify(step.input_mapping, null, 2),
  );
  const [mappingError, setMappingError] = useState<string | null>(null);

  useEffect(() => {
    setMappingText(JSON.stringify(step.input_mapping, null, 2));
    setMappingError(null);
  }, [step.uid, step.input_mapping]);

  const opKey = step.binding.kind === "operation" ? step.binding.operation_key : null;
  const opConfig = step.binding.kind === "operation" ? step.binding.config : null;
  const opDesc = opKey
    ? callables.find((c) => c.kind === "operation" && c.key === opKey)
    : undefined;
  const inlineKey =
    step.binding.kind === "program" ? step.binding.inline_coordinator_key ?? null : null;
  const inlineDesc = inlineKey
    ? callables.find((c) => c.kind === "program" && c.key === inlineKey)
    : undefined;
  const pinnedProgramId =
    step.binding.kind === "program" ? step.binding.program_id ?? null : null;
  const pinnedRevision =
    step.binding.kind === "program" ? step.binding.revision ?? null : null;

  useEffect(() => {
    if (!opKey || !opConfig) {
      setShape(null);
      setShapeError(null);
      return;
    }
    let active = true;
    void client
      .evaluateOperationShape(opKey, opConfig)
      .then((res) => {
        if (active) {
          setShape(res);
          setShapeError(null);
        }
      })
      .catch((err) => {
        if (active) {
          setShape(null);
          setShapeError(err instanceof Error ? err.message : "ShapeRule evaluation failed");
        }
      });
    return () => {
      active = false;
    };
  }, [client, opKey, opConfig]);

  const isEntry = graph.entry_steps.includes(step.uid);
  const readOnly = mode === "live";

  const updateBindingConfig = (nextConfig: JsonObject): void => {
    if (step.binding.kind === "operation") {
      onChangeGraph(
        mutateGraphUpdateStep(graph, {
          ...step,
          binding: { ...step.binding, config: nextConfig },
        }),
      );
    } else if (step.binding.inline_coordinator_key) {
      onChangeGraph(
        mutateGraphUpdateStep(graph, {
          ...step,
          binding: { ...step.binding, inline_config: nextConfig },
        }),
      );
    }
  };

  const pinnedChild = pinnedProgramId
    ? programs.find((p) => p.program_id === pinnedProgramId)
    : undefined;
  const newerChildRev =
    pinnedChild?.latest_revision && pinnedRevision && pinnedChild.latest_revision > pinnedRevision
      ? pinnedChild.latest_revision
      : null;

  return (
    <div className="space-y-4">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="truncate font-mono text-xs font-semibold text-foreground">{step.uid}</div>
          <div className="truncate font-mono text-[10px] text-muted-foreground">
            {opKey ?? inlineKey ?? (pinnedProgramId ? `program:${pinnedProgramId}` : "program")}
          </div>
        </div>
        {!readOnly && (
          <button
            type="button"
            aria-label={`Delete step ${step.uid}`}
            onClick={() => {
              onChangeGraph(mutateGraphDeleteStep(graph, step.uid));
              onDeleteStep(step.uid);
            }}
            className="rounded p-1 text-muted-foreground hover:bg-rose-500/10 hover:text-rose-400"
          >
            <Trash2 className="h-3.5 w-3.5" />
          </button>
        )}
      </div>

      {opDesc?.kind === "operation" && (
        <div className="flex flex-wrap items-center gap-1.5">
          <EffectsBadge effects={opDesc.effects} />
          <MediationBadge mediation={opDesc.mediation} />
          {opDesc.host_ports.map((hp) => (
            <span
              key={hp}
              className="rounded border border-border px-1.5 py-0.5 font-mono text-[10px] text-muted-foreground"
            >
              @host_port {hp}
            </span>
          ))}
        </div>
      )}

      {mode === "live" && (
        <LiveStepPanel
          stepOccurrences={stepOccurrences}
          stepApprovals={stepApprovals}
          onResolveApproval={onResolveApproval}
        />
      )}

      <div className="flex items-center justify-between border-b border-border pb-3">
        <label className="flex items-center gap-2 text-xs text-foreground">
          <input
            type="checkbox"
            disabled={readOnly}
            checked={isEntry}
            onChange={(e) => {
              const nextEntry = e.target.checked
                ? Array.from(new Set([...graph.entry_steps, step.uid]))
                : graph.entry_steps.filter((u) => u !== step.uid);
              onChangeGraph({ ...graph, entry_steps: nextEntry });
            }}
            className="h-3.5 w-3.5 accent-primary"
          />
          Entry CallStep
        </label>
        {step.binding.kind === "operation" && (
          <select
            aria-label="Approval policy"
            disabled={readOnly}
            value={step.binding.approval_policy ?? "none"}
            onChange={(e) => {
              if (step.binding.kind !== "operation") return;
              onChangeGraph(
                mutateGraphUpdateStep(graph, {
                  ...step,
                  binding: {
                    ...step.binding,
                    approval_policy: e.target.value as ApprovalPolicy,
                  },
                }),
              );
            }}
            className="rounded border border-border bg-background px-1.5 py-0.5 font-mono text-[10px] text-foreground"
          >
            <option value="none">approval: none</option>
            <option value="on_unsafe">approval: on_unsafe</option>
            <option value="required">approval: required</option>
          </select>
        )}
      </div>

      <StepEnvironmentSection
        graph={graph}
        step={step}
        profiles={executionProfiles}
        opMediation={opDesc?.kind === "operation" ? opDesc.mediation : undefined}
        readOnly={readOnly}
        onChangeGraph={onChangeGraph}
      />

      {newerChildRev !== null && pinnedProgramId && (
        <div className="flex items-center justify-between gap-2 rounded border border-amber-500/40 bg-amber-500/10 p-2 text-xs">
          <span className="text-amber-200">
            Child has @r{newerChildRev} (pinned @r{pinnedRevision})
          </span>
          {onAdoptChildRevision && (
            <button
              type="button"
              data-testid="adopt-child-rev-btn"
              onClick={() => void onAdoptChildRevision(pinnedProgramId, newerChildRev)}
              className="rounded border border-amber-400/50 bg-amber-500/20 px-2 py-0.5 font-mono text-[10px] text-amber-200 hover:bg-amber-500/30"
            >
              Adopt @r{newerChildRev}
            </button>
          )}
        </div>
      )}

      {opDesc?.kind === "operation" && (
        <div className="space-y-2">
          <div className="font-mono text-[10px] uppercase tracking-wider text-muted-foreground">
            Operation Config (`Ref[P]` schema-driven)
          </div>
          <SchemaConfigForm
            schema={opDesc.config_schema}
            value={step.binding.kind === "operation" ? step.binding.config : {}}
            onChange={updateBindingConfig}
            readOnly={readOnly}
            idPrefix={`step-${step.uid}`}
          />
        </div>
      )}

      {inlineDesc?.kind === "program" && (
        <div className="space-y-2">
          <div className="font-mono text-[10px] uppercase tracking-wider text-muted-foreground">
            Owned Inline Program Config
          </div>
          <SchemaConfigForm
            schema={inlineDesc.config_schema}
            value={step.binding.kind === "program" ? step.binding.inline_config ?? {} : {}}
            onChange={updateBindingConfig}
            readOnly={readOnly}
            idPrefix={`inline-${step.uid}`}
          />
        </div>
      )}

      <div className="space-y-1.5 border-t border-border pt-3">
        <label
          htmlFor={`input-map-${step.uid}`}
          className="font-mono text-[10px] uppercase tracking-wider text-muted-foreground"
        >
          Input Mapping (`input.*` / `results.*` / `values.*`)
        </label>
        <textarea
          id={`input-map-${step.uid}`}
          rows={3}
          disabled={readOnly}
          className={INPUT_CLS}
          value={mappingText}
          onChange={(e) => {
            const raw = e.target.value;
            setMappingText(raw);
            try {
              const parsed = JSON.parse(raw) as Record<string, string>;
              if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
                setMappingError("Must be a JSON object mapping field -> path");
                return;
              }
              setMappingError(null);
              onChangeGraph(mutateGraphUpdateStep(graph, { ...step, input_mapping: parsed }));
            } catch (err) {
              setMappingError(err instanceof Error ? err.message : "Invalid JSON");
            }
          }}
        />
        {mappingError && <p className="text-[10px] text-rose-400">{mappingError}</p>}
      </div>

      {opKey && (
        <div
          data-testid="shaperule-inspector"
          className="space-y-1.5 border-t border-border pt-3"
        >
          <div className="flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-wider text-muted-foreground">
            <Sparkles className="h-3 w-3 text-primary" />
            Live ShapeRule Binding
          </div>
          {shapeError ? (
            <p className="text-[11px] text-rose-400">{shapeError}</p>
          ) : shape ? (
            <div className="space-y-1 rounded border border-border bg-background p-2 font-mono text-[10px]">
              <div className="flex justify-between">
                <span className="text-muted-foreground">contract</span>
                <span className="text-violet-300">{shape.contract_key}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-muted-foreground">matched rules</span>
                <span className="text-foreground">
                  {shape.matched_rule_indices.length > 0
                    ? shape.matched_rule_indices.join(", ")
                    : "base"}
                </span>
              </div>
              {shape.required_host_ports.length > 0 && (
                <div className="text-amber-300">
                  host_ports: {shape.required_host_ports.join(", ")}
                </div>
              )}
            </div>
          ) : (
            <p className="text-[11px] text-muted-foreground">Evaluating ShapeRules…</p>
          )}
        </div>
      )}
    </div>
  );
}
