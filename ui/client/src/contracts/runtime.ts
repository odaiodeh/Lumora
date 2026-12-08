import { z } from "zod";
import { streamDeliverySchema } from "./catalog";
import { jsonObjectSchema, jsonValueSchema } from "./json";
import { pinnedConnectionGrantSchema } from "./resources";

export const executionPlacementSchema = z.enum(["trusted", "sandboxed"]);
export type ExecutionPlacement = z.infer<typeof executionPlacementSchema>;

export const executionProfileSummarySchema = z.object({
  name: z.string().min(1),
  runner_type: z.string().min(1),
  placement: executionPlacementSchema,
  is_default: z.boolean().default(false),
  supports_retained_environments: z.boolean().default(false),
  description: z.string().default(""),
});
export type ExecutionProfileSummary = z.infer<typeof executionProfileSummarySchema>;

export const executionProfileListSchema = z.object({
  default_profile: z.string().nullable().optional(),
  profiles: z.array(executionProfileSummarySchema).default([]),
});
export type ExecutionProfileList = z.infer<typeof executionProfileListSchema>;

export const budgetExhaustionModeSchema = z.enum(["fail_fast", "graceful"]);
export type BudgetExhaustionMode = z.infer<typeof budgetExhaustionModeSchema>;

export const executionBudgetSpecSchema = z.object({
  max_cost_microusd: z.number().int().nonnegative().nullable().optional(),
  max_tokens: z.number().int().nonnegative().nullable().optional(),
  max_wall_seconds: z.number().int().positive().nullable().optional(),
  exhaustion_mode: budgetExhaustionModeSchema.default("fail_fast"),
});
export type ExecutionBudgetSpec = z.infer<typeof executionBudgetSpecSchema>;

export const workLimitsSchema = z.object({
  max_dispatches: z.number().int().nonnegative().nullable().optional(),
  max_children: z.number().int().nonnegative().nullable().optional(),
  max_depth: z.number().int().nonnegative().nullable().optional(),
});
export type WorkLimits = z.infer<typeof workLimitsSchema>;

export const budgetScopeSchema = z.object({
  scope_id: z.string(),
  root_execution_id: z.string(),
  parent_scope_id: z.string().nullable().optional(),
  max_cost_microusd: z.number().int().nonnegative().nullable().optional(),
  max_tokens: z.number().int().nonnegative().nullable().optional(),
  deadline_epoch_ms: z.number().int().nonnegative().nullable().optional(),
  exhaustion_mode: budgetExhaustionModeSchema.default("fail_fast"),
});
export type BudgetScope = z.infer<typeof budgetScopeSchema>;

export const budgetScopeSnapshotSchema = z.object({
  scope: budgetScopeSchema,
  reserved_microusd: z.number().int().nonnegative().default(0),
  spent_microusd: z.number().int().nonnegative().default(0),
  reserved_tokens: z.number().int().nonnegative().default(0),
  spent_tokens: z.number().int().nonnegative().default(0),
  overrun_microusd: z.number().int().nonnegative().default(0),
  overrun_tokens: z.number().int().nonnegative().default(0),
  exhausted: z.boolean().default(false),
});
export type BudgetScopeSnapshot = z.infer<typeof budgetScopeSnapshotSchema>;

export const budgetScopeChainSchema = z.object({
  root_execution_id: z.string(),
  scope_ids: z.array(z.string()).min(1),
  deadline_epoch_ms: z.number().int().nonnegative().nullable().optional(),
  effective_exhaustion_mode: budgetExhaustionModeSchema.default("fail_fast"),
});
export type BudgetScopeChain = z.infer<typeof budgetScopeChainSchema>;

export const admissionRecordSchema = z.object({
  schema_version: z.literal("lumora.admission_record@1").default("lumora.admission_record@1"),
  admission_id: z.string().uuid(),
  root_execution_id: z.string(),
  execution_id: z.string(),
  parent_execution_id: z.string().nullable().optional(),
  tenant_id: z.string(),
  principal_id: z.string(),
  program_owner_id: z.string(),
  program_id: z.string().uuid(),
  program_revision: z.number().int().min(1),
  manifest_digest: z.string(),
  policy_digest: z.string(),
  placement: executionPlacementSchema,
  remote_execution: z.boolean().default(false),
  grants: z.array(pinnedConnectionGrantSchema).default([]),
  budget: budgetScopeChainSchema.nullable().optional(),
  work_limits: workLimitsSchema.nullable().optional(),
  idempotency_key: z.string().nullable().optional(),
  request_fingerprint: z.string(),
  admitted_at_epoch_ms: z.number().int().nonnegative(),
  record_digest: z.string(),
});
export type AdmissionRecord = z.infer<typeof admissionRecordSchema>;

export const executionRunStatusSchema = z.enum([
  "admitted",
  "running",
  "completed",
  "failed",
  "cancelled",
]);
export type ExecutionRunStatus = z.infer<typeof executionRunStatusSchema>;

export const admissionBudgetSummarySchema = z.object({
  scope_id: z.string(),
  spent_microusd: z.number().int().nonnegative().default(0),
  reserved_microusd: z.number().int().nonnegative().default(0),
  max_cost_microusd: z.number().int().nonnegative().nullable().optional(),
  spent_tokens: z.number().int().nonnegative().default(0),
  reserved_tokens: z.number().int().nonnegative().default(0),
  max_tokens: z.number().int().nonnegative().nullable().optional(),
  overrun_microusd: z.number().int().nonnegative().default(0),
  overrun_tokens: z.number().int().nonnegative().default(0),
  deadline_epoch_ms: z.number().int().nonnegative().nullable().optional(),
  exhausted: z.boolean().default(false),
  exhaustion_mode: budgetExhaustionModeSchema.default("fail_fast"),
});
export type AdmissionBudgetSummary = z.infer<typeof admissionBudgetSummarySchema>;

export const admissionSummarySchema = z.object({
  admission: admissionRecordSchema,
  status: executionRunStatusSchema.default("admitted"),
  error_message: z.string().nullable().optional(),
  budget_summary: admissionBudgetSummarySchema.nullable().optional(),
});
export type AdmissionSummary = z.infer<typeof admissionSummarySchema>;

export const executeAdmissionResultSchema = z.object({
  execution_id: z.string(),
  root_execution_id: z.string(),
  status: executionRunStatusSchema,
  output: jsonValueSchema.optional(),
  occurrences: z.number().int().nonnegative().default(0),
});
export type ExecuteAdmissionResult = z.infer<typeof executeAdmissionResultSchema>;

export const stepOccurrenceStatusSchema = z.enum([
  "running",
  "completed",
  "failed",
  "cancelled",
]);
export type StepOccurrenceStatus = z.infer<typeof stepOccurrenceStatusSchema>;

export const stepOccurrenceSchema = z.object({
  cursor: z.number().int().min(1),
  execution_id: z.string(),
  occurrence_key: z.string(),
  call_key: z.string(),
  target_kind: z.enum(["operation", "program"]),
  target_key: z.string(),
  attempt: z.number().int().min(1).default(1),
  status: stepOccurrenceStatusSchema,
  child_execution_id: z.string().nullable().optional(),
  started_epoch_ms: z.number().int().nonnegative(),
  finished_epoch_ms: z.number().int().nonnegative().nullable().optional(),
  error_message: z.string().nullable().optional(),
});
export type StepOccurrence = z.infer<typeof stepOccurrenceSchema>;

export const occurrenceCursorPageSchema = z.object({
  execution_id: z.string(),
  items: z.array(stepOccurrenceSchema).default([]),
  next_cursor: z.number().int().min(1).nullable().optional(),
  total: z.number().int().nonnegative().default(0),
  has_more: z.boolean().default(false),
});
export type OccurrenceCursorPage = z.infer<typeof occurrenceCursorPageSchema>;

export const executionEventRecordSchema = z.object({
  cursor: z.number().int().min(1),
  execution_id: z.string(),
  occurrence_key: z.string().nullable().optional(),
  call_key: z.string().nullable().optional(),
  event_type: z.string(),
  delivery: streamDeliverySchema,
  payload: jsonObjectSchema.default({}),
  emitted_epoch_ms: z.number().int().nonnegative(),
});
export type ExecutionEventRecord = z.infer<typeof executionEventRecordSchema>;

export const executionEventPageSchema = z.object({
  execution_id: z.string(),
  events: z.array(executionEventRecordSchema).default([]),
  base_cursor: z.number().int().nonnegative().default(0),
  next_cursor: z.number().int().min(1).nullable().optional(),
  has_more: z.boolean().default(false),
  gap_detected: z.boolean().default(false),
});
export type ExecutionEventPage = z.infer<typeof executionEventPageSchema>;

export const executionFrameSchema = z.object({
  sequence: z.number().int().min(1),
  delivery: streamDeliverySchema,
  event_type: z.string(),
  occurrence_key: z.string().optional(),
  payload: jsonObjectSchema.default({}),
  emitted_at_epoch_ms: z.number().int().nonnegative().optional(),
});
export type ExecutionFrame = z.infer<typeof executionFrameSchema>;

export const approvalRequestSchema = z.object({
  action: z.string(),
  summary: z.string(),
  arguments: jsonObjectSchema.default({}),
  idempotency_key: z.string().nullable().optional(),
});
export type ApprovalRequest = z.infer<typeof approvalRequestSchema>;

export const approvalDecisionSchema = z.object({
  approved: z.boolean(),
  reason: z.string().default(""),
  actor_id: z.string().nullable().optional(),
  decision_id: z.string().nullable().optional(),
  response: jsonValueSchema.optional(),
  expires_at_epoch_ms: z.number().int().nullable().optional(),
  superseded: z.boolean().default(false),
  subject_digest: z.string().nullable().optional(),
});
export type ApprovalDecision = z.infer<typeof approvalDecisionSchema>;

export const executionApprovalSchema = z.object({
  execution_id: z.string(),
  token_id: z.string(),
  call_key: z.string(),
  attempt: z.number().int().min(1),
  operation_key: z.string().nullable().optional(),
  approval_id: z.string(),
  status: z.enum(["pending", "decided", "expired"]),
  request: approvalRequestSchema,
  decision: approvalDecisionSchema.nullable().optional(),
});
export type ExecutionApproval = z.infer<typeof executionApprovalSchema>;

export const resolveApprovalResultSchema = z.object({
  execution_id: z.string(),
  approval_id: z.string(),
  decision: approvalDecisionSchema,
});
export type ResolveApprovalResult = z.infer<typeof resolveApprovalResultSchema>;

export const reviewDecisionSchema = z.enum(["approve", "reject"]);
export type ReviewDecision = z.infer<typeof reviewDecisionSchema>;

export const reviewStatusSchema = z.enum([
  "pending",
  "decided",
  "expired",
  "cancelled",
  "superseded",
]);
export type ReviewStatus = z.infer<typeof reviewStatusSchema>;

export const identitySchema = z.object({
  type: z.string(),
  id: z.string(),
  name: z.string().optional(),
});
export type Identity = z.infer<typeof identitySchema>;

export const reviewSpecificationSchema = z.object({
  prompt: z.string(),
  response_schema: jsonObjectSchema.default({}),
  decisions: z.array(reviewDecisionSchema).default(["approve", "reject"]),
  timeout_seconds: z.number().int().positive(),
  subject: jsonValueSchema,
});
export type ReviewSpecification = z.infer<typeof reviewSpecificationSchema>;

export const reviewResponseSchema = z.object({
  key: z.string(),
  decision: reviewDecisionSchema,
  data: jsonValueSchema.default({}),
  issued_by: identitySchema,
  recorded_at: z.string(),
});
export type ReviewResponse = z.infer<typeof reviewResponseSchema>;

export const reviewRecordSchema = z.object({
  review_id: z.string(),
  owner: identitySchema,
  root_execution_id: z.string(),
  execution_id: z.string(),
  key: z.string(),
  policy: z.string(),
  reviewers: z.array(z.string()),
  specification: reviewSpecificationSchema,
  created_at: z.string(),
  expires_at: z.string(),
  status: reviewStatusSchema,
  response: reviewResponseSchema.nullable().optional(),
  superseded_by: z.string().nullable().optional(),
  delivery_pending: z.boolean().default(false),
  revision: z.number().int().nonnegative().default(0),
});
export type ReviewRecord = z.infer<typeof reviewRecordSchema>;

export const reviewPageSchema = z.object({
  reviews: z.array(reviewRecordSchema),
  next_cursor: z.string().nullable().optional(),
});
export type ReviewPage = z.infer<typeof reviewPageSchema>;

export const subscriptionStatusSchema = z.enum(["active", "paused", "disabled"]);
export type SubscriptionStatus = z.infer<typeof subscriptionStatusSchema>;

export const servicePrincipalSchema = z.object({
  principal_id: z.string().regex(/^svc:[A-Za-z0-9._:@-]{1,120}$/),
  tenant_id: z.string().min(1),
  display_name: z.string().default(""),
});
export type ServicePrincipal = z.infer<typeof servicePrincipalSchema>;

export const cronEventSourceSchema = z.object({
  kind: z.literal("cron"),
  cron_expression: z.string().min(9),
  timezone: z.string().default("UTC"),
});
export type CronEventSource = z.infer<typeof cronEventSourceSchema>;

export const webhookEventSourceSchema = z.object({
  kind: z.literal("webhook"),
  path_slug: z.string().min(1),
  signature_header: z.string().default("X-Lumora-Signature-256"),
});
export type WebhookEventSource = z.infer<typeof webhookEventSourceSchema>;

export const streamEventSourceSchema = z.object({
  kind: z.literal("stream"),
  stream_key: z.string().min(1),
  topic: z.string().min(1),
  consumer_group: z.string().default("lumora"),
});
export type StreamEventSource = z.infer<typeof streamEventSourceSchema>;

export const eventSourceSchema = z.discriminatedUnion("kind", [
  cronEventSourceSchema,
  webhookEventSourceSchema,
  streamEventSourceSchema,
]);
export type EventSource = z.infer<typeof eventSourceSchema>;

export const subscriptionViewSchema = z.object({
  schema_version: z.literal("lumora.subscription@1").default("lumora.subscription@1"),
  subscription_id: z.string().uuid(),
  tenant_id: z.string(),
  owner_id: z.string(),
  name: z.string(),
  status: subscriptionStatusSchema,
  event_source: eventSourceSchema,
  program_id: z.string().uuid(),
  program_revision: z.number().int().min(1),
  run_as: servicePrincipalSchema,
  placement: executionPlacementSchema,
  remote_execution: z.boolean().default(false),
  budget_spec: executionBudgetSpecSchema.nullable().optional(),
  work_limits: workLimitsSchema.nullable().optional(),
  default_input: jsonObjectSchema.default({}),
  has_webhook_secret: z.boolean().default(false),
  version: z.number().int().min(1),
  created_at_epoch_ms: z.number().int().nonnegative(),
  updated_at_epoch_ms: z.number().int().nonnegative(),
});
export type SubscriptionView = z.infer<typeof subscriptionViewSchema>;

export const triggerDispatchResultSchema = z.object({
  subscription_id: z.string().uuid(),
  event_id: z.string(),
  event_source_kind: z.enum(["cron", "webhook", "stream"]),
  idempotency_key: z.string(),
  admission: admissionRecordSchema,
  merged_input: jsonObjectSchema.default({}),
});
export type TriggerDispatchResult = z.infer<typeof triggerDispatchResultSchema>;
