import { isJsonObject, type JsonObject, type JsonValue } from "../contracts";

export const REDACTED_SECRET_PLACEHOLDER = "[redacted]" as const;

export type SchemaFieldKind =
  | "ref"
  | "slot"
  | "secret"
  | "enum"
  | "boolean"
  | "number"
  | "string"
  | "json";

export interface SchemaFieldSpec {
  name: string;
  label: string;
  description: string;
  kind: SchemaFieldKind;
  required: boolean;
  defaultValue: JsonValue | undefined;
  enumValues: string[];
  refPortKey?: string;
  refScope?: string;
  slotContractKey?: string;
  slotProgramOnly?: boolean;
  isInteger?: boolean;
}

function hasSecretMarker(node: JsonObject): boolean {
  return (
    node.writeOnly === true ||
    node.format === "password" ||
    node.secret === true ||
    node["x-lumora-secret"] === true
  );
}

function unwrapSchema(raw: JsonObject, defs: JsonObject, depth = 0): JsonObject {
  if (depth > 8) return raw;
  const ref = raw.$ref;
  if (typeof ref === "string" && ref.startsWith("#/$defs/")) {
    const defName = ref.slice("#/$defs/".length);
    const resolved = defs[defName];
    if (isJsonObject(resolved)) {
      const merged: JsonObject = { ...resolved, ...raw };
      delete merged.$ref;
      return unwrapSchema(merged, defs, depth + 1);
    }
  }
  if (Array.isArray(raw.allOf) && raw.allOf.length > 0) {
    let merged: JsonObject = { ...raw };
    delete merged.allOf;
    for (const branch of raw.allOf) {
      if (isJsonObject(branch)) {
        const sub = unwrapSchema(branch, defs, depth + 1);
        merged = { ...sub, ...merged };
        if (hasSecretMarker(sub)) merged["x-lumora-secret"] = true;
      }
    }
    return merged;
  }
  const unionList = Array.isArray(raw.anyOf)
    ? raw.anyOf
    : Array.isArray(raw.oneOf)
      ? raw.oneOf
      : null;
  if (unionList) {
    const nonNull = unionList.find(
      (branch): branch is JsonObject => isJsonObject(branch) && branch.type !== "null",
    );
    if (nonNull) {
      const merged: JsonObject = { ...nonNull };
      if (raw.title !== undefined) merged.title = raw.title;
      if (raw.description !== undefined) merged.description = raw.description;
      if (raw.default !== undefined) merged.default = raw.default;
      if (hasSecretMarker(raw)) merged["x-lumora-secret"] = true;
      if (raw["x-lumora-ref"] !== undefined) merged["x-lumora-ref"] = raw["x-lumora-ref"];
      if (raw["x-lumora-slot"] !== undefined) merged["x-lumora-slot"] = raw["x-lumora-slot"];
      return unwrapSchema(merged, defs, depth + 1);
    }
  }
  return raw;
}

export function isSecretSchemaNode(raw: JsonObject, defs: JsonObject): boolean {
  const unwrapped = unwrapSchema(raw, defs);
  if (hasSecretMarker(raw) || hasSecretMarker(unwrapped)) return true;
  for (const key of ["anyOf", "oneOf", "allOf"] as const) {
    const list = raw[key];
    if (Array.isArray(list)) {
      if (list.some((branch) => isJsonObject(branch) && isSecretSchemaNode(branch, defs))) {
        return true;
      }
    }
  }
  return false;
}

export function extractSchemaFields(schema: JsonObject): SchemaFieldSpec[] {
  const props = schema.properties;
  if (!isJsonObject(props)) return [];
  const defs = isJsonObject(schema.$defs) ? schema.$defs : {};
  const requiredSet = new Set(
    Array.isArray(schema.required)
      ? schema.required.filter((item): item is string => typeof item === "string")
      : [],
  );

  const fields: SchemaFieldSpec[] = [];
  for (const [name, rawProp] of Object.entries(props)) {
    if (!isJsonObject(rawProp)) continue;
    const prop = unwrapSchema(rawProp, defs);
    const label = typeof prop.title === "string" && prop.title ? prop.title : name;
    const description = typeof prop.description === "string" ? prop.description : "";
    const required = requiredSet.has(name);
    const defaultValue = prop.default;

    const refMeta = prop["x-lumora-ref"];
    if (isJsonObject(refMeta) && typeof refMeta.port === "string") {
      fields.push({
        name,
        label,
        description,
        kind: "ref",
        required,
        defaultValue,
        enumValues: [],
        refPortKey: refMeta.port,
        refScope: typeof refMeta.scope === "string" ? refMeta.scope : "attempt_shared",
      });
      continue;
    }

    const slotMeta = prop["x-lumora-slot"];
    if (isJsonObject(slotMeta) && typeof slotMeta.contract === "string") {
      fields.push({
        name,
        label,
        description,
        kind: "slot",
        required,
        defaultValue,
        enumValues: [],
        slotContractKey: slotMeta.contract,
        slotProgramOnly: slotMeta.kind === "program",
      });
      continue;
    }

    const isSecret =
      isSecretSchemaNode(rawProp, defs) ||
      /(?:api_key|secret|password|token|private_key)$/i.test(name);
    if (isSecret && (prop.type === "string" || prop.type === undefined)) {
      fields.push({
        name,
        label,
        description,
        kind: "secret",
        required,
        defaultValue,
        enumValues: [],
      });
      continue;
    }

    if (Array.isArray(prop.enum) && prop.enum.length > 0) {
      const enumValues = prop.enum.map((v) => String(v));
      fields.push({
        name,
        label,
        description,
        kind: "enum",
        required,
        defaultValue,
        enumValues,
      });
      continue;
    }

    if (prop.type === "boolean") {
      fields.push({ name, label, description, kind: "boolean", required, defaultValue, enumValues: [] });
      continue;
    }
    if (prop.type === "number" || prop.type === "integer") {
      fields.push({
        name,
        label,
        description,
        kind: "number",
        required,
        defaultValue,
        enumValues: [],
        isInteger: prop.type === "integer",
      });
      continue;
    }
    if (prop.type === "string") {
      fields.push({ name, label, description, kind: "string", required, defaultValue, enumValues: [] });
      continue;
    }
    fields.push({ name, label, description, kind: "json", required, defaultValue, enumValues: [] });
  }
  return fields;
}

export function buildDefaultConfigFromSchema(schema: JsonObject): JsonObject {
  const result: JsonObject = {};
  for (const field of extractSchemaFields(schema)) {
    if (field.defaultValue !== undefined) {
      result[field.name] = field.defaultValue;
    } else if (field.kind === "boolean") {
      result[field.name] = false;
    } else if (field.kind === "enum" && field.enumValues[0] !== undefined) {
      result[field.name] = field.enumValues[0];
    } else if (field.required && field.kind === "string") {
      result[field.name] = "";
    }
  }
  return result;
}

function preserveNestedSecrets(
  nodeSchema: JsonObject,
  defs: JsonObject,
  draftValue: JsonValue,
  existingValue: JsonValue | undefined,
): JsonValue | undefined {
  const unwrapped = unwrapSchema(nodeSchema, defs);
  if (isSecretSchemaNode(nodeSchema, defs)) {
    if (draftValue === "" && existingValue === REDACTED_SECRET_PLACEHOLDER) {
      return REDACTED_SECRET_PLACEHOLDER;
    }
    return draftValue === "" ? undefined : draftValue;
  }
  if (isJsonObject(draftValue) && isJsonObject(unwrapped.properties)) {
    const existingObj = isJsonObject(existingValue) ? existingValue : undefined;
    const out: JsonObject = {};
    for (const [k, v] of Object.entries(draftValue)) {
      const propSchema = unwrapped.properties[k];
      if (isJsonObject(propSchema)) {
        const nextVal = preserveNestedSecrets(propSchema, defs, v, existingObj?.[k]);
        if (nextVal !== undefined) out[k] = nextVal;
      } else if (v !== undefined) {
        out[k] = v;
      }
    }
    return out;
  }
  if (Array.isArray(draftValue) && isJsonObject(unwrapped.items)) {
    const existingArr = Array.isArray(existingValue) ? existingValue : [];
    return draftValue
      .map((item, idx) =>
        preserveNestedSecrets(unwrapped.items as JsonObject, defs, item, existingArr[idx]),
      )
      .filter((item): item is JsonValue => item !== undefined);
  }
  return draftValue;
}

/** Preserve Tier-2 masked `[redacted]` values recursively when a secret field is left untouched. */
export function prepareConfigForSave(
  schema: JsonObject,
  draft: JsonObject,
  existingConfig?: JsonObject,
): JsonObject {
  const defs = isJsonObject(schema.$defs) ? schema.$defs : {};
  const fields = extractSchemaFields(schema);
  const secretNames = new Set(fields.filter((f) => f.kind === "secret").map((f) => f.name));
  const props = isJsonObject(schema.properties) ? schema.properties : {};
  const cleaned: JsonObject = {};
  for (const [key, value] of Object.entries(draft)) {
    if (secretNames.has(key)) {
      if (value === "" && existingConfig && existingConfig[key] === REDACTED_SECRET_PLACEHOLDER) {
        cleaned[key] = REDACTED_SECRET_PLACEHOLDER;
      } else if (value !== "") {
        cleaned[key] = value;
      }
      continue;
    }
    const propSchema = props[key];
    if (isJsonObject(propSchema)) {
      const preserved = preserveNestedSecrets(propSchema, defs, value, existingConfig?.[key]);
      if (preserved !== undefined) cleaned[key] = preserved;
      continue;
    }
    if (value !== undefined) {
      cleaned[key] = value;
    }
  }
  return cleaned;
}
