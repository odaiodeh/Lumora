import type * as C from "../../client/src/contracts";
import type * as P from "../../client/src/ports";
import type { InMemoryState } from "./inMemoryState";

export class InMemoryRuntimeHandlers
  implements P.AdmissionPort, P.ReviewPort, P.SubscriptionPort
{
  private readonly state: InMemoryState;

  constructor(state: InMemoryState) {
    this.state = state;
  }

  async listAdmissions(params?: {
    programId?: string;
    limit?: number;
    offset?: number;
  }): Promise<C.AdmissionSummary[]> {
    const items = params?.programId
      ? this.state.admissions.filter((a) => a.admission.program_id === params.programId)
      : [...this.state.admissions];
    const start = params?.offset ?? 0;
    return items.slice(start, start + (params?.limit ?? 50));
  }

  async admitExecution(command: P.CreateAdmissionCommand): Promise<C.AdmissionRecord> {
    const execId = command.execution_id ?? `exec-mem-${this.state.seq++}`;
    const digest = `${this.state.seq++}`.padStart(64, "b");
    const rec: C.AdmissionRecord = {
      schema_version: "lumora.admission_record@1",
      admission_id: this.state.nextUuid(),
      root_execution_id: command.parent_execution_id ?? execId,
      execution_id: execId,
      parent_execution_id: command.parent_execution_id ?? null,
      tenant_id: "default",
      principal_id: "user:local",
      program_owner_id: command.program_owner_id ?? "user:local",
      program_id: command.program_id,
      program_revision: command.program_revision,
      manifest_digest: digest,
      policy_digest: digest,
      placement: command.placement ?? "trusted",
      remote_execution: command.remote_execution ?? false,
      grants: [],
      budget: command.budget_spec
        ? {
            root_execution_id: execId,
            scope_ids: [`root_${execId}`],
            deadline_epoch_ms: command.budget_spec.max_wall_seconds
              ? Date.now() + command.budget_spec.max_wall_seconds * 1000
              : null,
            effective_exhaustion_mode: command.budget_spec.exhaustion_mode ?? "fail_fast",
          }
        : null,
      work_limits: command.work_limits ?? null,
      idempotency_key: command.idempotency_key ?? null,
      request_fingerprint: digest,
      admitted_at_epoch_ms: Date.now(),
      record_digest: digest,
    };
    this.state.admissions.unshift({ admission: rec, status: "admitted", budget_summary: null });
    return rec;
  }

  async getAdmission(executionId: string): Promise<C.AdmissionRecord> {
    const found = this.state.admissions.find((a) => a.admission.execution_id === executionId);
    if (!found) throw new Error(`Admission ${executionId} not found`);
    return found.admission;
  }

  async executeAdmission(
    executionId: string,
    _command: P.ExecuteAdmissionCommand,
  ): Promise<C.ExecuteAdmissionResult> {
    const summary = this.state.admissions.find((a) => a.admission.execution_id === executionId);
    if (!summary) throw new Error(`Admission ${executionId} not found`);
    summary.status = "completed";
    const occs = this.state.occurrencesByExecution.get(executionId) ?? [];
    return {
      execution_id: executionId,
      root_execution_id: summary.admission.root_execution_id,
      status: "completed",
      output: { ok: true },
      occurrences: occs.length,
    };
  }

  async listExecutionOccurrences(
    executionId: string,
    afterCursor = 0,
    limit = 100,
  ): Promise<C.OccurrenceCursorPage> {
    const all = this.state.occurrencesByExecution.get(executionId) ?? [];
    const filtered = all.filter((o) => o.cursor > afterCursor);
    const items = filtered.slice(0, limit);
    return {
      execution_id: executionId,
      items,
      next_cursor: items.length > 0 ? items[items.length - 1]!.cursor : null,
      total: all.length,
      has_more: filtered.length > limit,
    };
  }

  async listExecutionEvents(
    executionId: string,
    afterCursor = 0,
    limit = 200,
  ): Promise<C.ExecutionEventPage> {
    const all = this.state.eventsByExecution.get(executionId) ?? [];
    const baseCursor = all.length > 0 ? all[0]!.cursor : 0;
    const gapDetected = afterCursor > 0 && baseCursor > 1 && afterCursor < baseCursor - 1;
    const filtered = all.filter((ev) => ev.cursor > afterCursor);
    const events = filtered.slice(0, limit);
    return {
      execution_id: executionId,
      events,
      base_cursor: baseCursor,
      next_cursor: events.length > 0 ? events[events.length - 1]!.cursor : null,
      has_more: filtered.length > limit,
      gap_detected: gapDetected,
    };
  }

  async listBudgetScopes(rootExecutionId: string): Promise<C.BudgetScopeSnapshot[]> {
    return [...(this.state.budgetScopesByRoot.get(rootExecutionId) ?? [])];
  }

  async listExecutionApprovals(
    executionId: string,
    pendingOnly = false,
  ): Promise<C.ExecutionApproval[]> {
    const items = this.state.approvalsByExecution.get(executionId) ?? [];
    return pendingOnly ? items.filter((a) => a.status === "pending") : [...items];
  }

  async resolveExecutionApproval(
    executionId: string,
    approvalId: string,
    command: P.ResolveApprovalCommand,
  ): Promise<C.ResolveApprovalResult> {
    const items = this.state.approvalsByExecution.get(executionId) ?? [];
    const target = items.find(
      (a) =>
        a.approval_id === approvalId &&
        (command.token_id === undefined || a.token_id === command.token_id),
    );
    if (!target) throw new Error(`Approval ${approvalId} not found`);
    const decision = {
      approved: command.approved,
      reason: command.reason ?? "",
      actor_id: "user:local",
      superseded: false,
    };
    target.status = "decided";
    target.decision = decision;
    return { execution_id: executionId, approval_id: approvalId, decision };
  }

  async listReviewInbox(): Promise<C.ReviewPage> {
    return { reviews: [...this.state.reviews], next_cursor: null };
  }

  async listExecutionReviews(rootExecutionId: string): Promise<C.ReviewPage> {
    return {
      reviews: this.state.reviews.filter((r) => r.root_execution_id === rootExecutionId),
      next_cursor: null,
    };
  }

  async respondToReview(reviewId: string, command: P.SubmitReviewCommand): Promise<C.ReviewRecord> {
    const found = this.state.reviews.find((r) => r.review_id === reviewId);
    if (!found) throw new Error(`Review ${reviewId} not found`);
    found.status = "decided";
    found.response = {
      key: command.key,
      decision: command.decision,
      data: command.data ?? {},
      issued_by: { type: "user", id: "local" },
      recorded_at: new Date().toISOString(),
    };
    return { ...found };
  }

  async listSubscriptions(): Promise<C.SubscriptionView[]> {
    return [...this.state.subscriptions];
  }

  async createSubscription(command: P.CreateSubscriptionCommand): Promise<C.SubscriptionView> {
    const now = Date.now();
    const created: C.SubscriptionView = {
      schema_version: "lumora.subscription@1",
      subscription_id: this.state.nextUuid(),
      tenant_id: "default",
      owner_id: "user:local",
      name: command.name,
      status: "active",
      event_source: command.event_source,
      program_id: command.program_id,
      program_revision: command.program_revision,
      run_as: command.run_as,
      placement: command.placement ?? "trusted",
      remote_execution: command.remote_execution ?? false,
      budget_spec: command.budget_spec ?? null,
      work_limits: command.work_limits ?? null,
      default_input: command.default_input ?? {},
      has_webhook_secret: Boolean(command.webhook_secret),
      version: 1,
      created_at_epoch_ms: now,
      updated_at_epoch_ms: now,
    };
    this.state.subscriptions.unshift(created);
    return created;
  }

  async updateSubscriptionStatus(
    subscriptionId: string,
    status: C.SubscriptionStatus,
  ): Promise<C.SubscriptionView> {
    const sub = this.state.subscriptions.find((s) => s.subscription_id === subscriptionId);
    if (!sub) throw new Error(`Subscription ${subscriptionId} not found`);
    sub.status = status;
    sub.version += 1;
    return { ...sub };
  }

  async deleteSubscription(subscriptionId: string): Promise<void> {
    this.state.subscriptions = this.state.subscriptions.filter(
      (s) => s.subscription_id !== subscriptionId,
    );
  }

  async dispatchSubscription(
    subscriptionId: string,
    command: P.DispatchSubscriptionCommand,
  ): Promise<C.TriggerDispatchResult> {
    const sub = this.state.subscriptions.find((s) => s.subscription_id === subscriptionId);
    if (!sub) throw new Error(`Subscription ${subscriptionId} not found`);
    const admission = await this.admitExecution({
      program_id: sub.program_id,
      program_revision: sub.program_revision,
      placement: sub.placement,
      idempotency_key: `sub:${subscriptionId}:${command.event_id}`,
    });
    return {
      subscription_id: subscriptionId,
      event_id: command.event_id,
      event_source_kind: sub.event_source.kind,
      idempotency_key: `sub:${subscriptionId}:${command.event_id}`,
      admission,
      merged_input: { ...sub.default_input, ...command.payload },
    };
  }
}
