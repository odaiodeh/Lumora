import { z } from "zod";
import { conditionOpSchema, effectsSchema, mediationSchema } from "./catalog";
import { jsonObjectSchema, jsonValueSchema } from "./json";

export const GRAPH_COORDINATOR_KEY = "lumora.graph@1" as const;

export const channelReducerSchema = z.enum(["single", "append", "merge_map"]);
export type ChannelReducer = z.infer<typeof channelReducerSchema>;

export const stateChannelSchema = z.object({
  name: z.string().min(1),
  reducer: channelReducerSchema.default("single"),
  default: jsonValueSchema.optional(),
});
export type StateChannel = z.infer<typeof stateChannelSchema>;

export const channelWriteSchema = z.object({
  channel: z.string().min(1),
  source_expr: z.string().min(1),
});
export type ChannelWrite = z.infer<typeof channelWriteSchema>;

export const approvalPolicySchema = z.enum(["none", "required", "on_unsafe"]);
export type ApprovalPolicy = z.infer<typeof approvalPolicySchema>;

export const retryPolicySchema = z.object({
  max_attempts: z.number().int().min(1).max(20).default(1),
  initial_backoff_seconds: z.number().positive().default(1.0),
  max_backoff_seconds: z.number().positive().default(60.0),
  backoff_coefficient: z.number().min(1.0).default(2.0),
});
export type RetryPolicy = z.infer<typeof retryPolicySchema>;

export const ownedEnvironmentSpecSchema = z.object({
  kind: z.literal("owned"),
  profile: z.string().min(1),
  description: z.string().default(""),
});
export type OwnedEnvironmentSpec = z.infer<typeof ownedEnvironmentSpecSchema>;

export const importedEnvironmentSpecSchema = z.object({
  kind: z.literal("imported"),
  description: z.string().default(""),
});
export type ImportedEnvironmentSpec = z.infer<typeof importedEnvironmentSpecSchema>;

export const namedEnvironmentSpecSchema = z.discriminatedUnion("kind", [
  ownedEnvironmentSpecSchema,
  importedEnvironmentSpecSchema,
]);
export type NamedEnvironmentSpec = z.infer<typeof namedEnvironmentSpecSchema>;

export const operationBindingSchema = z.object({
  kind: z.literal("operation"),
  operation_key: z.string().min(1),
  operation_id: z.string().uuid().nullable().optional(),
  config: jsonObjectSchema.default({}),
  placement_profile: z.string().nullable().optional(),
  environment: z.string().nullable().optional(),
  retry_policy: retryPolicySchema.optional(),
  approval_policy: approvalPolicySchema.optional(),
});
export type OperationBinding = z.infer<typeof operationBindingSchema>;

export const programBindingSchema = z.object({
  kind: z.literal("program"),
  program_id: z.string().uuid().nullable().optional(),
  revision: z.number().int().min(1).nullable().optional(),
  inline_coordinator_key: z.string().nullable().optional(),
  inline_config: jsonObjectSchema.nullable().optional(),
  environment_imports: z.record(z.string(), z.string()).default({}),
});
export type ProgramBinding = z.infer<typeof programBindingSchema>;

export const callBindingSchema = z.discriminatedUnion("kind", [
  operationBindingSchema,
  programBindingSchema,
]);
export type CallBinding = z.infer<typeof callBindingSchema>;

export const callStepSchema = z.object({
  uid: z.string().min(1),
  binding: callBindingSchema,
  input_mapping: z.record(z.string(), z.string()).default({}),
  channel_writes: z.array(channelWriteSchema).default([]),
  timeout_seconds: z.number().positive().nullable().optional(),
});
export type CallStep = z.infer<typeof callStepSchema>;

export const matchCaseSchema = z.object({
  equals: jsonValueSchema,
  targets: z.array(z.string()).default([]),
  end: z.boolean().default(false),
});
export type MatchCase = z.infer<typeof matchCaseSchema>;

export const matchRouteSchema = z.object({
  kind: z.literal("match"),
  source_expr: z.string().min(1),
  cases: z.array(matchCaseSchema).default([]),
  default_targets: z.array(z.string()).default([]),
  default_end: z.boolean().default(false),
});
export type MatchRoute = z.infer<typeof matchRouteSchema>;

export const ruleClauseSchema = z.object({
  path: z.string().min(1),
  op: conditionOpSchema,
  value: jsonValueSchema.optional(),
  targets: z.array(z.string()).default([]),
  end: z.boolean().default(false),
});
export type RuleClause = z.infer<typeof ruleClauseSchema>;

export const ruleRouteSchema = z.object({
  kind: z.literal("rule"),
  rules: z.array(ruleClauseSchema).default([]),
  default_targets: z.array(z.string()).default([]),
  default_end: z.boolean().default(false),
});
export type RuleRoute = z.infer<typeof ruleRouteSchema>;

export const graphRouteSchema = z.discriminatedUnion("kind", [
  matchRouteSchema,
  ruleRouteSchema,
]);
export type GraphRoute = z.infer<typeof graphRouteSchema>;

export const graphEdgeSchema = z.object({
  source: z.string().min(1),
  target: z.string().min(1),
});
export type GraphEdge = z.infer<typeof graphEdgeSchema>;

export const graphLayoutMetadataSchema = z.object({
  positions: z.record(z.string(), z.object({ x: z.number(), y: z.number() })).default({}),
  viewport: z.record(z.string(), z.number()).default({}),
});
export type GraphLayoutMetadata = z.infer<typeof graphLayoutMetadataSchema>;

export const graphDraftSchema = z.object({
  entry_steps: z.array(z.string().min(1)).default([]),
  steps: z.array(callStepSchema).default([]),
  edges: z.array(graphEdgeSchema).default([]),
  routes: z.record(z.string(), graphRouteSchema).default({}),
  channels: z.array(stateChannelSchema).default([]),
  environments: z.record(z.string(), namedEnvironmentSpecSchema).default({}),
  output_mapping: z.record(z.string(), z.string()).default({}),
  max_steps: z.number().int().min(1).max(2000).default(200),
  inline_value_threshold_bytes: z.number().int().min(256).default(32768),
  layout: graphLayoutMetadataSchema.nullable().optional(),
});
export type GraphDraft = z.infer<typeof graphDraftSchema>;

export const programDraftSchema = z.object({
  program_id: z.string().uuid(),
  owner_id: z.string().min(1),
  name: z.string().min(1),
  coordinator_key: z.string().min(1),
  config: jsonObjectSchema.default({}),
  version: z.number().int().min(1),
  latest_revision: z.number().int().min(1).nullable().optional(),
  updated_at: z.string(),
});
export type ProgramDraft = z.infer<typeof programDraftSchema>;

export const pinnedResourceRefSchema = z.object({
  resource_id: z.string().uuid(),
  type_key: z.string(),
  version: z.number().int().min(1),
  provides: z.array(z.string()).default([]),
});
export type PinnedResourceRef = z.infer<typeof pinnedResourceRefSchema>;

export const pinnedOperationBindingSchema = z.object({
  slot_path: z.string(),
  operation_key: z.string(),
  effective_contract: z.string(),
  input_schema: jsonObjectSchema.default({}),
  output_schema: jsonObjectSchema.default({}),
  effects: effectsSchema,
  mediation: mediationSchema,
  supports_reconcile: z.boolean().default(false),
  adapter_key: z.string().nullable().optional(),
  required_host_ports: z.array(z.string()).default([]),
  placement_profile: z.string().nullable().optional(),
  environment: z.string().nullable().optional(),
  resource_refs: z.array(z.string().uuid()).default([]),
});
export type PinnedOperationBinding = z.infer<typeof pinnedOperationBindingSchema>;

export const pinnedProgramBindingSchema = z.object({
  slot_path: z.string(),
  program_id: z.string().uuid().nullable().optional(),
  revision: z.number().int().min(1).nullable().optional(),
  content_digest: z.string().nullable().optional(),
  inline_coordinator_key: z.string().nullable().optional(),
  inline_config_schema: jsonObjectSchema.default({}),
  inline_input_schema: jsonObjectSchema.default({}),
  inline_output_schema: jsonObjectSchema.default({}),
  adapter_key: z.string().nullable().optional(),
  effective_contract: z.string(),
  environment_imports: z.record(z.string(), z.string()).default({}),
});
export type PinnedProgramBinding = z.infer<typeof pinnedProgramBindingSchema>;

export const revisionManifestSchema = z.object({
  schema_version: z.literal("lumora.revision_manifest@1").default("lumora.revision_manifest@1"),
  program_id: z.string().uuid(),
  revision: z.number().int().min(1),
  owner_id: z.string(),
  name: z.string(),
  coordinator_key: z.string(),
  contract_key: z.string(),
  config_schema: jsonObjectSchema.default({}),
  input_schema: jsonObjectSchema.default({}),
  output_schema: jsonObjectSchema.default({}),
  operation_bindings: z.array(pinnedOperationBindingSchema).default([]),
  program_bindings: z.array(pinnedProgramBindingSchema).default([]),
  resource_closure: z.array(pinnedResourceRefSchema).default([]),
  environments: z.record(z.string(), namedEnvironmentSpecSchema).default({}),
  content_digest: z.string(),
});
export type RevisionManifest = z.infer<typeof revisionManifestSchema>;

export const storedRevisionSchema = z.object({
  program_id: z.string().uuid(),
  revision: z.number().int().min(1),
  owner_id: z.string(),
  name: z.string(),
  coordinator_key: z.string(),
  config: jsonObjectSchema.default({}),
  manifest: jsonObjectSchema.default({}),
  content_digest: z.string(),
  published_at: z.string(),
});
export type StoredRevision = z.infer<typeof storedRevisionSchema>;

export const driftKindSchema = z.enum([
  "coordinator_removed",
  "operation_removed",
  "shape_changed",
  "resource_missing",
  "resource_version_drift",
  "child_program_revision_available",
]);
export type DriftKind = z.infer<typeof driftKindSchema>;

export const driftItemSchema = z.object({
  kind: driftKindSchema,
  target: z.string(),
  pinned: z.string().default(""),
  current: z.string().default(""),
  severity: z.enum(["breaking", "advisory"]).default("advisory"),
});
export type DriftItem = z.infer<typeof driftItemSchema>;

export const driftReportSchema = z.object({
  program_id: z.string().uuid(),
  revision: z.number().int().min(1),
  has_drift: z.boolean(),
  has_breaking_drift: z.boolean(),
  items: z.array(driftItemSchema).default([]),
});
export type DriftReport = z.infer<typeof driftReportSchema>;
