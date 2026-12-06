import { z } from "zod";
import { jsonObjectSchema } from "./json";

export const effectsSchema = z.enum(["pure", "idempotent", "reconcilable", "unsafe"]);
export type Effects = z.infer<typeof effectsSchema>;

export const mediationSchema = z.enum(["full", "none"]);
export type Mediation = z.infer<typeof mediationSchema>;

export const trustTierSchema = z.enum(["trusted_code", "untrusted_sandbox"]);
export type TrustTier = z.infer<typeof trustTierSchema>;

export const scopeSchema = z.enum(["attempt_shared", "edge_isolated"]);
export type Scope = z.infer<typeof scopeSchema>;

export const conditionOpSchema = z.enum([
  "equals",
  "not_equals",
  "in",
  "exists",
  "truthy",
  "falsy",
]);
export type ConditionOp = z.infer<typeof conditionOpSchema>;

export const streamDeliverySchema = z.enum(["delta", "latest", "durable"]);
export type StreamDelivery = z.infer<typeof streamDeliverySchema>;

export const refFieldDescriptorSchema = z.object({
  path: z.string(),
  port_key: z.string(),
  scope: scopeSchema.default("attempt_shared"),
  required: z.boolean().default(true),
  is_collection: z.boolean().default(false),
  segments: z.array(z.string()).default([]),
});
export type RefFieldDescriptor = z.infer<typeof refFieldDescriptorSchema>;

export const slotRequiresSchema = z.object({
  effects_in: z.array(effectsSchema).nullable().optional(),
  mediation_in: z.array(mediationSchema).nullable().optional(),
  requires_stream: z.boolean().default(false),
  stream_deliveries: z.array(streamDeliverySchema).default([]),
  required_families: z.array(z.string()).default([]),
  tags: z.array(z.string()).default([]),
});
export type SlotRequires = z.infer<typeof slotRequiresSchema>;

export const slotFieldDescriptorSchema = z.object({
  path: z.string(),
  contract_key: z.string(),
  program_only: z.boolean().default(false),
  requires: slotRequiresSchema.nullable().optional(),
  required: z.boolean().default(true),
  is_collection: z.boolean().default(false),
  segments: z.array(z.string()).default([]),
});
export type SlotFieldDescriptor = z.infer<typeof slotFieldDescriptorSchema>;

export const configConditionSchema = z.object({
  path: z.string(),
  op: conditionOpSchema,
  value: z.unknown().optional(),
});

export const shapeRuleSchema = z.object({
  when: z.array(configConditionSchema).default([]),
  contract: z.string().nullable().optional(),
  require_host_ports: z.array(z.string()).default([]),
  input_schema_field: z.string().nullable().optional(),
  output_schema_field: z.string().nullable().optional(),
  require_slots: z.record(z.string(), z.string()).default({}),
  description: z.string().default(""),
});
export type ShapeRule = z.infer<typeof shapeRuleSchema>;

export const resourceDescriptorSchema = z.object({
  key: z.string(),
  provides: z.array(z.string()),
  config_schema: jsonObjectSchema,
  ref_fields: z.array(refFieldDescriptorSchema).default([]),
  host_ports: z.array(z.string()).default([]),
  supports_probe: z.boolean().default(false),
  title: z.string().default(""),
  description: z.string().default(""),
  plugin_key: z.string(),
  trust_tier: trustTierSchema,
});
export type ResourceDescriptor = z.infer<typeof resourceDescriptorSchema>;

export const operationDescriptorSchema = z.object({
  key: z.string(),
  implements: z.array(z.string()),
  config_schema: jsonObjectSchema,
  ref_fields: z.array(refFieldDescriptorSchema).default([]),
  effects: effectsSchema.default("unsafe"),
  mediation: mediationSchema.default("none"),
  host_ports: z.array(z.string()).default([]),
  shape_rules: z.array(shapeRuleSchema).default([]),
  supports_reconcile: z.boolean().default(false),
  tags: z.array(z.string()).default([]),
  title: z.string().default(""),
  description: z.string().default(""),
  plugin_key: z.string(),
  trust_tier: trustTierSchema,
});
export type OperationDescriptor = z.infer<typeof operationDescriptorSchema>;

export const coordinatorDescriptorSchema = z.object({
  key: z.string(),
  implements: z.string(),
  config_schema: jsonObjectSchema,
  slot_fields: z.array(slotFieldDescriptorSchema).default([]),
  tags: z.array(z.string()).default([]),
  title: z.string().default(""),
  description: z.string().default(""),
  plugin_key: z.string(),
  trust_tier: trustTierSchema,
});
export type CoordinatorDescriptor = z.infer<typeof coordinatorDescriptorSchema>;

export const callableDescriptorSchema = z.discriminatedUnion("kind", [
  operationDescriptorSchema.extend({ kind: z.literal("operation") }),
  coordinatorDescriptorSchema.extend({ kind: z.literal("program") }),
]);
export type CallableDescriptor = z.infer<typeof callableDescriptorSchema>;

export const effectiveShapeSchema = z.object({
  contract_key: z.string(),
  input_schema: jsonObjectSchema,
  output_schema: jsonObjectSchema,
  event_schema: jsonObjectSchema.nullable().optional(),
  required_host_ports: z.array(z.string()).default([]),
  required_slots: z.record(z.string(), z.string()).default({}),
  matched_rule_indices: z.array(z.number().int()).default([]),
});
export type EffectiveShape = z.infer<typeof effectiveShapeSchema>;

export const probeStatusSchema = z.enum(["ok", "degraded", "failed"]);
export type ProbeStatus = z.infer<typeof probeStatusSchema>;

export const probeResultSchema = z.object({
  status: probeStatusSchema,
  message: z.string().default(""),
  latency_ms: z.number().int().nonnegative().nullable().optional(),
  details: jsonObjectSchema.default({}),
});
export type ProbeResult = z.infer<typeof probeResultSchema>;
