import { z } from "zod";
import * as C from "../contracts";
import type * as P from "../ports";
import {
  buildQuery,
  ControlPlaneApiError,
  HttpTransport,
  type ControlPlaneClientConfig,
} from "./httpTransport";

export { ControlPlaneApiError };
export type { ControlPlaneClientConfig };

const enc = encodeURIComponent;

export class ControlPlaneClient implements P.ControlPlanePort {
  private readonly http: HttpTransport;

  constructor(config: ControlPlaneClientConfig = {}) {
    this.http = new HttpTransport(config);
  }

  listCallables(params?: P.ListCallablesParams): Promise<C.CallableDescriptor[]> {
    const q = buildQuery({
      contract: params?.contract,
      kind: params?.kind,
      include_adapted: params?.includeAdapted ? true : undefined,
    });
    return this.http.request("GET", `/api/callables${q}`, z.array(C.callableDescriptorSchema));
  }

  listOperations(contract?: string): Promise<C.OperationDescriptor[]> {
    const q = buildQuery({ contract });
    return this.http.request("GET", `/api/operations${q}`, z.array(C.operationDescriptorSchema));
  }

  listResourceTypes(provides?: string): Promise<C.ResourceDescriptor[]> {
    const q = buildQuery({ provides });
    return this.http.request("GET", `/api/resources/types${q}`, z.array(C.resourceDescriptorSchema));
  }

  evaluateOperationShape(operationKey: string, config: C.JsonObject): Promise<C.EffectiveShape> {
    return this.http.request(
      "POST",
      `/api/operations/${enc(operationKey)}/shape`,
      C.effectiveShapeSchema,
      { config },
    );
  }

  listResources(params?: P.ListResourcesParams): Promise<C.ResourcePage> {
    const q = buildQuery({
      provides: params?.provides,
      type: params?.type,
      offset: params?.offset,
      limit: params?.limit,
    });
    return this.http.request("GET", `/api/resources${q}`, C.resourcePageSchema);
  }

  createResource(command: P.CreateResourceCommand): Promise<C.ResourceView> {
    return this.http.request("POST", "/api/resources", C.resourceViewSchema, command);
  }

  updateResource(resourceId: string, command: P.UpdateResourceCommand): Promise<C.ResourceView> {
    return this.http.request("PUT", `/api/resources/${enc(resourceId)}`, C.resourceViewSchema, command);
  }

  deleteResource(resourceId: string, expectedVersion?: number): Promise<void> {
    const q = buildQuery({ expected_version: expectedVersion });
    return this.http.request("DELETE", `/api/resources/${enc(resourceId)}${q}`, null);
  }

  probeResourceInline(command: P.ProbeInlineCommand): Promise<C.ProbeResult> {
    return this.http.request("POST", "/api/resources/probe", C.probeResultSchema, command);
  }

  probeResourceSaved(resourceId: string, timeoutSeconds?: number): Promise<C.ProbeResult> {
    const q = buildQuery({ timeout_seconds: timeoutSeconds });
    return this.http.request("POST", `/api/resources/${enc(resourceId)}/probe${q}`, C.probeResultSchema);
  }

  listPrograms(): Promise<C.ProgramDraft[]> {
    return this.http.request("GET", "/api/programs", z.array(C.programDraftSchema));
  }

  getProgram(programId: string): Promise<C.ProgramDraft> {
    return this.http.request("GET", `/api/programs/${enc(programId)}`, C.programDraftSchema);
  }

  createProgram(command: P.CreateProgramCommand): Promise<C.ProgramDraft> {
    return this.http.request("POST", "/api/programs", C.programDraftSchema, command);
  }

  updateProgram(programId: string, command: P.UpdateProgramCommand): Promise<C.ProgramDraft> {
    return this.http.request("PUT", `/api/programs/${enc(programId)}`, C.programDraftSchema, command);
  }

  deleteProgram(programId: string, expectedVersion?: number): Promise<void> {
    const q = buildQuery({ expected_version: expectedVersion });
    return this.http.request("DELETE", `/api/programs/${enc(programId)}${q}`, null);
  }

  publishProgram(programId: string): Promise<C.StoredRevision> {
    return this.http.request("POST", `/api/programs/${enc(programId)}/publish`, C.storedRevisionSchema);
  }

  republishProgram(programId: string): Promise<C.StoredRevision> {
    return this.http.request("POST", `/api/programs/${enc(programId)}/republish`, C.storedRevisionSchema);
  }

  adoptChildRevision(
    programId: string,
    childProgramId: string,
    targetRevision: number,
  ): Promise<C.ProgramDraft> {
    return this.http.request("POST", `/api/programs/${enc(programId)}/adopt-revision`, C.programDraftSchema, {
      child_program_id: childProgramId,
      target_revision: targetRevision,
    });
  }

  listRevisions(programId: string): Promise<C.StoredRevision[]> {
    return this.http.request("GET", `/api/programs/${enc(programId)}/revisions`, z.array(C.storedRevisionSchema));
  }

  getRevision(programId: string, revision: number): Promise<C.StoredRevision> {
    return this.http.request(
      "GET",
      `/api/programs/${enc(programId)}/revisions/${revision}`,
      C.storedRevisionSchema,
    );
  }

  getDrift(programId: string, revision: number): Promise<C.DriftReport> {
    return this.http.request("GET", `/api/programs/${enc(programId)}/revisions/${revision}/drift`, C.driftReportSchema);
  }

  listOAuthApps(): Promise<C.OAuthAppView[]> {
    return this.http.request("GET", "/api/connections/apps", z.array(C.oauthAppViewSchema));
  }

  listConnections(providerKey?: string): Promise<C.ConnectionView[]> {
    const q = buildQuery({ provider_key: providerKey });
    return this.http.request("GET", `/api/connections${q}`, z.array(C.connectionViewSchema));
  }

  startOAuth(command: P.StartOAuthCommand): Promise<C.OAuthStartResult> {
    return this.http.request("POST", "/api/connections/oauth/start", C.oauthStartResultSchema, command);
  }

  completeOAuth(command: P.CompleteOAuthCommand): Promise<C.ConnectionView> {
    return this.http.request("POST", "/api/connections/oauth/callback", C.connectionViewSchema, command);
  }

  revokeConnection(connectionId: string): Promise<C.ConnectionView> {
    return this.http.request("POST", `/api/connections/${enc(connectionId)}/revoke`, C.connectionViewSchema);
  }

  deleteConnection(connectionId: string): Promise<void> {
    return this.http.request("DELETE", `/api/connections/${enc(connectionId)}`, null);
  }

  listAdmissions(params?: {
    programId?: string;
    limit?: number;
    offset?: number;
  }): Promise<C.AdmissionSummary[]> {
    const q = buildQuery({
      program_id: params?.programId,
      limit: params?.limit,
      offset: params?.offset,
    });
    return this.http.request("GET", `/api/admissions${q}`, z.array(C.admissionSummarySchema));
  }

  admitExecution(command: P.CreateAdmissionCommand): Promise<C.AdmissionRecord> {
    return this.http.request("POST", "/api/admissions", C.admissionRecordSchema, command);
  }

  getAdmission(executionId: string): Promise<C.AdmissionRecord> {
    return this.http.request("GET", `/api/admissions/${enc(executionId)}`, C.admissionRecordSchema);
  }

  executeAdmission(
    executionId: string,
    command: P.ExecuteAdmissionCommand,
  ): Promise<C.ExecuteAdmissionResult> {
    return this.http.request(
      "POST",
      `/api/admissions/${enc(executionId)}/execute`,
      C.executeAdmissionResultSchema,
      command,
    );
  }

  listExecutionOccurrences(
    executionId: string,
    afterCursor = 0,
    limit = 100,
  ): Promise<C.OccurrenceCursorPage> {
    const q = buildQuery({ after_cursor: afterCursor, limit });
    return this.http.request(
      "GET",
      `/api/executions/${enc(executionId)}/occurrences${q}`,
      C.occurrenceCursorPageSchema,
    );
  }

  listExecutionEvents(
    executionId: string,
    afterCursor = 0,
    limit = 200,
  ): Promise<C.ExecutionEventPage> {
    const q = buildQuery({ after_cursor: afterCursor, limit });
    return this.http.request(
      "GET",
      `/api/executions/${enc(executionId)}/events${q}`,
      C.executionEventPageSchema,
    );
  }

  listBudgetScopes(rootExecutionId: string): Promise<C.BudgetScopeSnapshot[]> {
    return this.http.request(
      "GET",
      `/api/budgets/${enc(rootExecutionId)}/scopes`,
      z.array(C.budgetScopeSnapshotSchema),
    );
  }

  listExecutionApprovals(
    executionId: string,
    pendingOnly = false,
  ): Promise<C.ExecutionApproval[]> {
    const q = buildQuery({ pending_only: pendingOnly ? true : undefined });
    return this.http.request(
      "GET",
      `/api/admissions/${enc(executionId)}/approvals${q}`,
      z.array(C.executionApprovalSchema),
    );
  }

  resolveExecutionApproval(
    executionId: string,
    approvalId: string,
    command: P.ResolveApprovalCommand,
  ): Promise<C.ResolveApprovalResult> {
    return this.http.request(
      "POST",
      `/api/admissions/${enc(executionId)}/approvals/${enc(approvalId)}/resolve`,
      C.resolveApprovalResultSchema,
      command,
    );
  }

  listReviewInbox(after = "", limit = 50): Promise<C.ReviewPage> {
    const q = buildQuery({ after: after || undefined, limit });
    return this.http.request("GET", `/api/reviews/inbox${q}`, C.reviewPageSchema);
  }

  listExecutionReviews(rootExecutionId: string): Promise<C.ReviewPage> {
    return this.http.request("GET", `/api/executions/${enc(rootExecutionId)}/reviews`, C.reviewPageSchema);
  }

  respondToReview(reviewId: string, command: P.SubmitReviewCommand): Promise<C.ReviewRecord> {
    return this.http.request("POST", `/api/reviews/${enc(reviewId)}/responses`, C.reviewRecordSchema, command);
  }

  listSubscriptions(): Promise<C.SubscriptionView[]> {
    return this.http.request("GET", "/api/subscriptions", z.array(C.subscriptionViewSchema));
  }

  createSubscription(command: P.CreateSubscriptionCommand): Promise<C.SubscriptionView> {
    return this.http.request("POST", "/api/subscriptions", C.subscriptionViewSchema, command);
  }

  updateSubscriptionStatus(
    subscriptionId: string,
    status: C.SubscriptionStatus,
    expectedVersion: number,
  ): Promise<C.SubscriptionView> {
    return this.http.request("POST", `/api/subscriptions/${enc(subscriptionId)}/status`, C.subscriptionViewSchema, {
      status,
      expected_version: expectedVersion,
    });
  }

  deleteSubscription(subscriptionId: string, expectedVersion: number): Promise<void> {
    const q = buildQuery({ expected_version: expectedVersion });
    return this.http.request("DELETE", `/api/subscriptions/${enc(subscriptionId)}${q}`, null);
  }

  dispatchSubscription(
    subscriptionId: string,
    command: P.DispatchSubscriptionCommand,
  ): Promise<C.TriggerDispatchResult> {
    return this.http.request(
      "POST",
      `/api/subscriptions/${enc(subscriptionId)}/dispatch`,
      C.triggerDispatchResultSchema,
      command,
    );
  }

  listExecutionProfiles(): Promise<C.ExecutionProfileList> {
    return this.http.request("GET", "/api/execution-profiles", C.executionProfileListSchema);
  }
}
