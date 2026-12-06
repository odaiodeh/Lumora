import { useState } from "react";
import { Play, X } from "lucide-react";
import {
  isJsonObject,
  type BudgetExhaustionMode,
  type ExecutionBudgetSpec,
  type ExecutionPlacement,
  type JsonValue,
  type ProgramDraft,
} from "../../contracts";
import { parseExactNonNegSafeInt } from "../../domain";
import { useControlPlane } from "../shared/ControlPlaneContext";

interface RunLaunchDialogProps {
  program: ProgramDraft;
  onLaunched: (executionId: string) => void;
  onClose: () => void;
}

const INPUT_CLS =
  "w-full rounded border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground focus:border-primary focus:outline-none";

export function RunLaunchDialog({ program, onLaunched, onClose }: RunLaunchDialogProps) {
  const { client } = useControlPlane();
  const [inputText, setInputText] = useState('{\n  "text": "hello-studio"\n}');
  const [placement, setPlacement] = useState<ExecutionPlacement>("trusted");
  const [maxCostMicro, setMaxCostMicro] = useState("500000");
  const [maxTokens, setMaxTokens] = useState("");
  const [maxWallSec, setMaxWallSec] = useState("300");
  const [exhaustionMode, setExhaustionMode] = useState<BudgetExhaustionMode>("fail_fast");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleLaunch = async (): Promise<void> => {
    setError(null);
    let parsedInput: JsonValue;
    try {
      parsedInput = JSON.parse(inputText) as JsonValue;
    } catch (err) {
      setError(err instanceof Error ? err.message : "Input must be valid JSON");
      return;
    }
    if (!isJsonObject(parsedInput)) {
      setError("Input payload must be a JSON object");
      return;
    }

    const costParsed = parseExactNonNegSafeInt(maxCostMicro, "max_microusd");
    if (!costParsed.ok) {
      setError(costParsed.error);
      return;
    }
    const tokensParsed = parseExactNonNegSafeInt(maxTokens, "max_tokens");
    if (!tokensParsed.ok) {
      setError(tokensParsed.error);
      return;
    }
    const wallParsed = parseExactNonNegSafeInt(maxWallSec, "max_wall_sec");
    if (!wallParsed.ok) {
      setError(wallParsed.error);
      return;
    }
    if (wallParsed.value !== null && wallParsed.value < 1) {
      setError("max_wall_sec must be at least 1 second");
      return;
    }

    const budgetSpec: ExecutionBudgetSpec | undefined =
      costParsed.value === null && tokensParsed.value === null && wallParsed.value === null
        ? undefined
        : {
            max_cost_microusd: costParsed.value,
            max_tokens: tokensParsed.value,
            max_wall_seconds: wallParsed.value,
            exhaustion_mode: exhaustionMode,
          };

    setRunning(true);
    try {
      let revision = program.latest_revision;
      if (!revision) {
        const published = await client.publishProgram(program.program_id);
        revision = published.revision;
      }
      const admission = await client.admitExecution({
        program_id: program.program_id,
        program_revision: revision,
        placement,
        budget_spec: budgetSpec,
      });
      await client.executeAdmission(admission.execution_id, {
        input_data: parsedInput,
        wait: false,
      });
      onLaunched(admission.execution_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to launch execution");
    } finally {
      setRunning(false);
    }
  };

  return (
    <div
      role="dialog"
      aria-label="Run Program"
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm"
    >
      <div className="w-full max-w-md rounded-md border border-border bg-surface shadow-2xl">
        <div className="flex items-center justify-between border-b border-border px-4 py-3">
          <div>
            <h2 className="text-sm font-medium text-foreground">Run {program.name}</h2>
            <p className="font-mono text-[11px] text-muted-foreground">
              {program.coordinator_key} ·{" "}
              {program.latest_revision ? `@r${program.latest_revision}` : "will publish @r1"}
            </p>
          </div>
          <button
            type="button"
            aria-label="Close Run dialog"
            onClick={onClose}
            className="rounded p-1 text-muted-foreground hover:bg-accent hover:text-foreground"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="space-y-3 p-4">
          <div className="space-y-1">
            <label htmlFor="run-input-json" className="text-xs font-medium text-foreground">
              Input Payload (JSON Object)
            </label>
            <textarea
              id="run-input-json"
              rows={4}
              className={INPUT_CLS}
              value={inputText}
              onChange={(e) => setInputText(e.target.value)}
            />
          </div>

          <div className="grid grid-cols-2 gap-2.5">
            <div className="space-y-1">
              <label htmlFor="run-placement" className="text-xs font-medium text-foreground">
                Placement
              </label>
              <select
                id="run-placement"
                className={INPUT_CLS}
                value={placement}
                onChange={(e) => setPlacement(e.target.value as ExecutionPlacement)}
              >
                <option value="trusted">trusted (local host)</option>
                <option value="sandboxed">sandboxed (isolated host)</option>
              </select>
            </div>
            <div className="space-y-1">
              <label htmlFor="run-budget-mode" className="text-xs font-medium text-foreground">
                Budget Exhaustion
              </label>
              <select
                id="run-budget-mode"
                className={INPUT_CLS}
                value={exhaustionMode}
                onChange={(e) => setExhaustionMode(e.target.value as BudgetExhaustionMode)}
              >
                <option value="fail_fast">FAIL_FAST</option>
                <option value="graceful">GRACEFUL</option>
              </select>
            </div>
          </div>

          <div className="grid grid-cols-3 gap-2">
            <div className="space-y-1">
              <label htmlFor="run-max-uusd" className="font-mono text-[10px] text-muted-foreground">
                max_microusd
              </label>
              <input
                id="run-max-uusd"
                type="text"
                inputMode="numeric"
                className={INPUT_CLS}
                value={maxCostMicro}
                onChange={(e) => setMaxCostMicro(e.target.value)}
              />
            </div>
            <div className="space-y-1">
              <label htmlFor="run-max-tokens" className="font-mono text-[10px] text-muted-foreground">
                max_tokens
              </label>
              <input
                id="run-max-tokens"
                type="text"
                inputMode="numeric"
                placeholder="optional"
                className={INPUT_CLS}
                value={maxTokens}
                onChange={(e) => setMaxTokens(e.target.value)}
              />
            </div>
            <div className="space-y-1">
              <label htmlFor="run-max-wall" className="font-mono text-[10px] text-muted-foreground">
                max_wall_sec
              </label>
              <input
                id="run-max-wall"
                type="text"
                inputMode="numeric"
                className={INPUT_CLS}
                value={maxWallSec}
                onChange={(e) => setMaxWallSec(e.target.value)}
              />
            </div>
          </div>

          {error && (
            <div
              role="alert"
              className="rounded border border-rose-500/40 bg-rose-500/10 px-2.5 py-2 text-xs text-rose-300"
            >
              {error}
            </div>
          )}
        </div>

        <div className="flex items-center justify-end gap-2 border-t border-border px-4 py-3">
          <button
            type="button"
            onClick={onClose}
            className="rounded border border-border px-3 py-1.5 text-xs text-muted-foreground hover:bg-accent hover:text-foreground"
          >
            Cancel
          </button>
          <button
            type="button"
            data-testid="confirm-run-btn"
            disabled={running}
            onClick={() => void handleLaunch()}
            className="inline-flex items-center gap-1.5 rounded bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground hover:opacity-90 disabled:opacity-50"
          >
            <Play className="h-3.5 w-3.5" />
            {running ? "Admitting & Launching…" : "Admit & Run"}
          </button>
        </div>
      </div>
    </div>
  );
}
