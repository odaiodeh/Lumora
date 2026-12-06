import { useEffect, useMemo, useState } from "react";
import type { CallableDescriptor, JsonObject, JsonValue, ResourceView } from "../../contracts";
import {
  extractSchemaFields,
  REDACTED_SECRET_PLACEHOLDER,
  type SchemaFieldSpec,
} from "../../domain";
import { useControlPlane } from "./ControlPlaneContext";

interface SchemaConfigFormProps {
  schema: JsonObject;
  value: JsonObject;
  onChange: (next: JsonObject) => void;
  readOnly?: boolean;
  idPrefix?: string;
}

const INPUT_CLS =
  "w-full rounded border border-border bg-background px-2.5 py-1.5 font-mono text-xs text-foreground placeholder:text-muted-foreground focus:border-primary focus:outline-none focus:ring-1 focus:ring-primary disabled:opacity-60";

export function SchemaConfigForm({
  schema,
  value,
  onChange,
  readOnly = false,
  idPrefix = "cfg",
}: SchemaConfigFormProps) {
  const { client } = useControlPlane();
  const fields = useMemo(() => extractSchemaFields(schema), [schema]);
  const [resourcesByPort, setResourcesByPort] = useState<Record<string, ResourceView[]>>({});
  const [callablesBySlot, setCallablesBySlot] = useState<Record<string, CallableDescriptor[]>>({});
  const [jsonErrors, setJsonErrors] = useState<Record<string, string>>({});

  useEffect(() => {
    let active = true;
    const ports = Array.from(
      new Set(fields.map((f) => f.refPortKey).filter((p): p is string => Boolean(p))),
    );
    const slots = fields.filter((f) => f.kind === "slot" && f.slotContractKey);

    void Promise.all(
      ports.map(async (portKey) => {
        try {
          const page = await client.listResources({ provides: portKey, limit: 200 });
          if (active) {
            setResourcesByPort((prev) => ({ ...prev, [portKey]: page.resources }));
          }
        } catch {
          if (active) setResourcesByPort((prev) => ({ ...prev, [portKey]: [] }));
        }
      }),
    );

    void Promise.all(
      slots.map(async (slot) => {
        const key = `${slot.slotContractKey}:${slot.slotProgramOnly ? "program" : "any"}`;
        try {
          const items = await client.listCallables({
            contract: slot.slotContractKey,
            kind: slot.slotProgramOnly ? "program" : "any",
          });
          if (active) {
            setCallablesBySlot((prev) => ({ ...prev, [key]: items }));
          }
        } catch {
          if (active) setCallablesBySlot((prev) => ({ ...prev, [key]: [] }));
        }
      }),
    );

    return () => {
      active = false;
    };
  }, [client, fields]);

  const setField = (name: string, nextVal: JsonValue | undefined): void => {
    const next: JsonObject = { ...value };
    if (nextVal === undefined) {
      delete next[name];
    } else {
      next[name] = nextVal;
    }
    onChange(next);
  };

  if (fields.length === 0) {
    return (
      <p className="text-xs text-muted-foreground">
        No configurable fields declared in schema.
      </p>
    );
  }

  return (
    <div className="space-y-3">
      {fields.map((field) => (
        <FieldRow
          key={field.name}
          field={field}
          id={`${idPrefix}-${field.name}`}
          current={value[field.name]}
          readOnly={readOnly}
          resources={field.refPortKey ? (resourcesByPort[field.refPortKey] ?? []) : []}
          callables={
            field.slotContractKey
              ? (callablesBySlot[
                  `${field.slotContractKey}:${field.slotProgramOnly ? "program" : "any"}`
                ] ?? [])
              : []
          }
          jsonError={jsonErrors[field.name]}
          onJsonError={(msg) =>
            setJsonErrors((prev) => {
              const next = { ...prev };
              if (msg) next[field.name] = msg;
              else delete next[field.name];
              return next;
            })
          }
          onChange={(nextVal) => setField(field.name, nextVal)}
        />
      ))}
    </div>
  );
}

interface FieldRowProps {
  field: SchemaFieldSpec;
  id: string;
  current: JsonValue | undefined;
  readOnly: boolean;
  resources: ResourceView[];
  callables: CallableDescriptor[];
  jsonError?: string;
  onJsonError: (msg: string | null) => void;
  onChange: (nextVal: JsonValue | undefined) => void;
}

function FieldRow({
  field,
  id,
  current,
  readOnly,
  resources,
  callables,
  jsonError,
  onJsonError,
  onChange,
}: FieldRowProps) {
  const [rawJson, setRawJson] = useState(() =>
    current !== undefined ? JSON.stringify(current, null, 2) : "",
  );

  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between gap-2">
        <label htmlFor={id} className="text-[11px] font-medium text-foreground">
          {field.label}
          {field.required && <span className="ml-0.5 text-rose-400">*</span>}
        </label>
        {field.refPortKey && (
          <span className="font-mono text-[10px] text-sky-400">
            Ref[{field.refPortKey}]
          </span>
        )}
        {field.slotContractKey && (
          <span className="font-mono text-[10px] text-violet-300">
            {field.slotProgramOnly ? "ProgramSlot" : "Slot"}[{field.slotContractKey}]
          </span>
        )}
        {field.kind === "secret" && (
          <span className="font-mono text-[10px] text-amber-300">secret</span>
        )}
      </div>

      {field.kind === "ref" ? (
        <select
          id={id}
          aria-label={field.label}
          disabled={readOnly}
          className={INPUT_CLS}
          value={typeof current === "string" ? current : ""}
          onChange={(e) => onChange(e.target.value || undefined)}
        >
          <option value="">
            {resources.length > 0
              ? `Select ${field.refPortKey} resource…`
              : `No saved resources provide ${field.refPortKey}`}
          </option>
          {resources.map((res) => (
            <option key={res.resource_id} value={res.resource_id}>
              {res.name} ({res.type_key} · v{res.version})
            </option>
          ))}
        </select>
      ) : field.kind === "slot" ? (
        <select
          id={id}
          aria-label={field.label}
          disabled={readOnly}
          className={INPUT_CLS}
          value={
            typeof current === "object" && current !== null && !Array.isArray(current)
              ? String(current.operation_key ?? current.inline_coordinator_key ?? "")
              : ""
          }
          onChange={(e) => {
            const key = e.target.value;
            if (!key) {
              onChange(undefined);
              return;
            }
            const picked = callables.find((c) => c.key === key);
            if (picked?.kind === "program") {
              onChange({
                kind: "program",
                inline_coordinator_key: picked.key,
                inline_config: {},
                environment_imports: {},
              });
            } else {
              onChange({ kind: "operation", operation_key: key, config: {} });
            }
          }}
        >
          <option value="">Select {field.slotContractKey} callable…</option>
          {callables.map((c) => (
            <option key={c.key} value={c.key}>
              [{c.kind === "program" ? "PROGRAM" : "OP"}] {c.title || c.key} ({c.key})
            </option>
          ))}
        </select>
      ) : field.kind === "secret" ? (
        <input
          id={id}
          aria-label={field.label}
          type="password"
          disabled={readOnly}
          className={INPUT_CLS}
          placeholder={
            current === REDACTED_SECRET_PLACEHOLDER
              ? "[redacted] — leave blank to preserve existing secret"
              : "Enter secret value…"
          }
          value={current === REDACTED_SECRET_PLACEHOLDER ? "" : typeof current === "string" ? current : ""}
          onChange={(e) => onChange(e.target.value)}
        />
      ) : field.kind === "enum" ? (
        <select
          id={id}
          aria-label={field.label}
          disabled={readOnly}
          className={INPUT_CLS}
          value={typeof current === "string" ? current : field.enumValues[0] ?? ""}
          onChange={(e) => onChange(e.target.value)}
        >
          {field.enumValues.map((opt) => (
            <option key={opt} value={opt}>
              {opt}
            </option>
          ))}
        </select>
      ) : field.kind === "boolean" ? (
        <label className="flex items-center gap-2 text-xs text-muted-foreground">
          <input
            id={id}
            type="checkbox"
            disabled={readOnly}
            checked={Boolean(current)}
            onChange={(e) => onChange(e.target.checked)}
            className="h-3.5 w-3.5 rounded border-border accent-primary"
          />
          <span>{field.description || "Enabled"}</span>
        </label>
      ) : field.kind === "number" ? (
        <input
          id={id}
          aria-label={field.label}
          type="number"
          step={field.isInteger ? 1 : "any"}
          disabled={readOnly}
          className={INPUT_CLS}
          value={typeof current === "number" ? current : ""}
          onChange={(e) => {
            if (e.target.value === "") {
              onChange(undefined);
              return;
            }
            const parsed = field.isInteger
              ? Number.parseInt(e.target.value, 10)
              : Number.parseFloat(e.target.value);
            if (Number.isFinite(parsed)) onChange(parsed);
          }}
        />
      ) : field.kind === "string" ? (
        <input
          id={id}
          aria-label={field.label}
          type="text"
          disabled={readOnly}
          className={INPUT_CLS}
          value={typeof current === "string" ? current : ""}
          onChange={(e) => onChange(e.target.value)}
        />
      ) : (
        <div className="space-y-1">
          <textarea
            id={id}
            aria-label={field.label}
            rows={3}
            disabled={readOnly}
            className={INPUT_CLS}
            value={rawJson}
            onChange={(e) => {
              const text = e.target.value;
              setRawJson(text);
              if (!text.trim()) {
                onJsonError(null);
                onChange(undefined);
                return;
              }
              try {
                onChange(JSON.parse(text) as JsonValue);
                onJsonError(null);
              } catch (err) {
                onJsonError(err instanceof Error ? err.message : "Invalid JSON");
              }
            }}
          />
          {jsonError && <p className="text-[10px] text-rose-400">{jsonError}</p>}
        </div>
      )}

      {field.description && field.kind !== "boolean" && (
        <p className="text-[10px] text-muted-foreground">{field.description}</p>
      )}
    </div>
  );
}
