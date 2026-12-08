import type {
  AdmissionRecord,
  AdmissionSummary,
  BudgetScopeSnapshot,
  CallableDescriptor,
  ConnectionView,
  DriftReport,
  EffectiveShape,
  EventSource,
  ExecuteAdmissionResult,
  ExecutionApproval,
  ExecutionBudgetSpec,
  ExecutionEventPage,
  ExecutionPlacement,
  ExecutionProfileList,
  JsonObject,
  JsonValue,
  OAuthAppView,
  OAuthStartResult,
  OccurrenceCursorPage,
  OperationDescriptor,
  ProbeResult,
  ProgramDraft,
  ResolveApprovalResult,
  ResourceDescriptor,
  ResourcePage,
  ResourceView,
  ReviewDecision,
  ReviewPage,
  ReviewRecord,
  ServicePrincipal,
  StoredRevision,
  SubscriptionStatus,
  SubscriptionView,
  TriggerDispatchResult,
  WorkLimits,
} from "../contracts";

export interface ListCallablesParams {
  contract?: string;
  kind?: "any" | "operation" | "program";
  includeAdapted?: boolean;
}

export interface ListResourcesParams {
  provides?: string;
  type?: string;
  offset?: number;
  limit?: number;
}

export interface CreateResourceCommand {
  type: string;
  name: string;
  config: JsonObject;
}

export interface UpdateResourceCommand {
  name?: string;
  config: JsonObject;
  expected_version?: number;
}

export interface ProbeInlineCommand {
  type: string;
  config: JsonObject;
  timeout_seconds?: number;
}

export interface CreateProgramCommand {
  name: string;
  coordinator_key: string;
  config: JsonObject;
}

export interface UpdateProgramCommand {
  name?: string;
  config: JsonObject;
  expected_version?: number;
}

export interface StartOAuthCommand {
  provider_key: string;
  display_name?: string;
  scopes?: string[];
  reauthorize_connection_id?: string;
}

export interface CompleteOAuthCommand {
  state: string;
  code: string;
}

export interface CreateAdmissionCommand {
  program_id: string;
  program_revision: number;
  program_owner_id?: string;
  execution_id?: string;
  parent_execution_id?: string;
  placement?: ExecutionPlacement;
  remote_execution?: boolean;
  budget_spec?: ExecutionBudgetSpec;
  work_limits?: WorkLimits;
  idempotency_key?: string;
  connection_overrides?: Record<string, string>;
}

export interface ExecuteAdmissionCommand {
  input_data: JsonObject;
  wait?: boolean;
}

export interface ResolveApprovalCommand {
  approved: boolean;
  reason?: string;
  token_id?: string;
}

export interface SubmitReviewCommand {
  key: string;
  expected_revision: number;
  decision: ReviewDecision;
  data?: JsonValue;
}

export interface CreateSubscriptionCommand {
  name: string;
  event_source: EventSource;
  program_id: string;
  program_revision: number;
  run_as: ServicePrincipal;
  placement?: ExecutionPlacement;
  remote_execution?: boolean;
  budget_spec?: ExecutionBudgetSpec;
  work_limits?: WorkLimits;
  default_input?: JsonObject;
  webhook_secret?: string;
}

export interface DispatchSubscriptionCommand {
  event_id: string;
  payload: JsonObject;
}

export interface CatalogPort {
  listCallables(params?: ListCallablesParams): Promise<CallableDescriptor[]>;
  listOperations(contract?: string): Promise<OperationDescriptor[]>;
  listResourceTypes(provides?: string): Promise<ResourceDescriptor[]>;
  evaluateOperationShape(operationKey: string, config: JsonObject): Promise<EffectiveShape>;
}

export interface ResourcePort {
  listResources(params?: ListResourcesParams): Promise<ResourcePage>;
  createResource(command: CreateResourceCommand): Promise<ResourceView>;
  updateResource(resourceId: string, command: UpdateResourceCommand): Promise<ResourceView>;
  deleteResource(resourceId: string, expectedVersion?: number): Promise<void>;
  probeResourceInline(command: ProbeInlineCommand): Promise<ProbeResult>;
  probeResourceSaved(resourceId: string, timeoutSeconds?: number): Promise<ProbeResult>;
}

export interface ProgramPort {
  listPrograms(): Promise<ProgramDraft[]>;
  getProgram(programId: string): Promise<ProgramDraft>;
  createProgram(command: CreateProgramCommand): Promise<ProgramDraft>;
  updateProgram(programId: string, command: UpdateProgramCommand): Promise<ProgramDraft>;
  deleteProgram(programId: string, expectedVersion?: number): Promise<void>;
  publishProgram(programId: string): Promise<StoredRevision>;
  republishProgram(programId: string): Promise<StoredRevision>;
  adoptChildRevision(
    programId: string,
    childProgramId: string,
    targetRevision: number,
  ): Promise<ProgramDraft>;
  listRevisions(programId: string): Promise<StoredRevision[]>;
  getRevision(programId: string, revision: number): Promise<StoredRevision>;
  getDrift(programId: string, revision: number): Promise<DriftReport>;
}

export interface ConnectionPort {
  listOAuthApps(): Promise<OAuthAppView[]>;
  listConnections(providerKey?: string): Promise<ConnectionView[]>;
  startOAuth(command: StartOAuthCommand): Promise<OAuthStartResult>;
  completeOAuth(command: CompleteOAuthCommand): Promise<ConnectionView>;
  revokeConnection(connectionId: string): Promise<ConnectionView>;
  deleteConnection(connectionId: string): Promise<void>;
}

export interface AdmissionPort {
  listAdmissions(params?: {
    programId?: string;
    limit?: number;
    offset?: number;
  }): Promise<AdmissionSummary[]>;
  admitExecution(command: CreateAdmissionCommand): Promise<AdmissionRecord>;
  getAdmission(executionId: string): Promise<AdmissionRecord>;
  executeAdmission(
    executionId: string,
    command: ExecuteAdmissionCommand,
  ): Promise<ExecuteAdmissionResult>;
  listExecutionOccurrences(
    executionId: string,
    afterCursor?: number,
    limit?: number,
  ): Promise<OccurrenceCursorPage>;
  listExecutionEvents(
    executionId: string,
    afterCursor?: number,
    limit?: number,
  ): Promise<ExecutionEventPage>;
  listBudgetScopes(rootExecutionId: string): Promise<BudgetScopeSnapshot[]>;
  listExecutionApprovals(
    executionId: string,
    pendingOnly?: boolean,
  ): Promise<ExecutionApproval[]>;
  resolveExecutionApproval(
    executionId: string,
    approvalId: string,
    command: ResolveApprovalCommand,
  ): Promise<ResolveApprovalResult>;
}

export interface ReviewPort {
  listReviewInbox(after?: string, limit?: number): Promise<ReviewPage>;
  listExecutionReviews(rootExecutionId: string): Promise<ReviewPage>;
  respondToReview(reviewId: string, command: SubmitReviewCommand): Promise<ReviewRecord>;
}

export interface SubscriptionPort {
  listSubscriptions(): Promise<SubscriptionView[]>;
  createSubscription(command: CreateSubscriptionCommand): Promise<SubscriptionView>;
  updateSubscriptionStatus(
    subscriptionId: string,
    status: SubscriptionStatus,
    expectedVersion: number,
  ): Promise<SubscriptionView>;
  deleteSubscription(subscriptionId: string, expectedVersion: number): Promise<void>;
  dispatchSubscription(
    subscriptionId: string,
    command: DispatchSubscriptionCommand,
  ): Promise<TriggerDispatchResult>;
}

export interface ExecutionProfilePort {
  listExecutionProfiles(): Promise<ExecutionProfileList>;
}

export type ControlPlanePort = CatalogPort &
  ResourcePort &
  ProgramPort &
  ConnectionPort &
  AdmissionPort &
  ReviewPort &
  SubscriptionPort &
  ExecutionProfilePort;
