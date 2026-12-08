import type * as C from "../../client/src/contracts";
import type * as P from "../../client/src/ports";
import { InMemoryRuntimeHandlers } from "./inMemoryRuntime";
import { InMemoryState, type InMemorySeed } from "./inMemoryState";

export type { InMemorySeed };

export class InMemoryControlPlaneClient implements P.ControlPlanePort {
  private readonly state: InMemoryState;
  private readonly runtime: InMemoryRuntimeHandlers;

  constructor(seed: InMemorySeed = {}) {
    this.state = new InMemoryState(seed);
    this.runtime = new InMemoryRuntimeHandlers(this.state);
  }

  async listCallables(params?: P.ListCallablesParams): Promise<C.CallableDescriptor[]> {
    return this.state.callables.filter((item) => {
      if (params?.kind && params.kind !== "any" && item.kind !== params.kind) return false;
      if (params?.contract) {
        return item.kind === "operation"
          ? item.implements.includes(params.contract)
          : item.implements === params.contract;
      }
      return true;
    });
  }

  async listOperations(contract?: string): Promise<C.OperationDescriptor[]> {
    const ops = this.state.callables.filter(
      (item): item is C.OperationDescriptor & { kind: "operation" } => item.kind === "operation",
    );
    return contract ? ops.filter((op) => op.implements.includes(contract)) : ops;
  }

  async listResourceTypes(provides?: string): Promise<C.ResourceDescriptor[]> {
    return provides
      ? this.state.resourceTypes.filter((desc) => desc.provides.includes(provides))
      : [...this.state.resourceTypes];
  }

  async evaluateOperationShape(operationKey: string, _config: C.JsonObject): Promise<C.EffectiveShape> {
    const op = this.state.callables.find(
      (item): item is C.OperationDescriptor & { kind: "operation" } =>
        item.kind === "operation" && item.key === operationKey,
    );
    return {
      contract_key: op?.implements[0] ?? "lumora.any@1",
      input_schema: { type: "object", properties: {} },
      output_schema: { type: "object", properties: {} },
      required_host_ports: op?.host_ports ?? [],
      required_slots: {},
      matched_rule_indices: [],
    };
  }

  async listResources(params?: P.ListResourcesParams): Promise<C.ResourcePage> {
    let items = [...this.state.resources];
    if (params?.provides) {
      const allowedTypes = new Set(
        this.state.resourceTypes
          .filter((t) => t.provides.includes(params.provides ?? ""))
          .map((t) => t.key),
      );
      items = items.filter((r) => allowedTypes.has(r.type_key));
    }
    if (params?.type) {
      items = items.filter((r) => r.type_key === params.type);
    }
    const offset = params?.offset ?? 0;
    const limit = params?.limit ?? 50;
    return { resources: items.slice(offset, offset + limit), total: items.length, offset, limit };
  }

  async createResource(command: P.CreateResourceCommand): Promise<C.ResourceView> {
    const now = new Date().toISOString();
    const created: C.ResourceView = {
      resource_id: this.state.nextUuid(),
      type_key: command.type,
      name: command.name,
      owner_id: "user:local",
      config: { ...command.config },
      has_secrets: false,
      version: 1,
      created_at: now,
      updated_at: now,
    };
    this.state.resources.unshift(created);
    return created;
  }

  async updateResource(resourceId: string, command: P.UpdateResourceCommand): Promise<C.ResourceView> {
    const idx = this.state.resources.findIndex((r) => r.resource_id === resourceId);
    if (idx < 0) throw new Error(`Resource ${resourceId} not found`);
    const prev = this.state.resources[idx]!;
    const updated: C.ResourceView = {
      ...prev,
      name: command.name ?? prev.name,
      config: { ...command.config },
      version: prev.version + 1,
      updated_at: new Date().toISOString(),
    };
    this.state.resources[idx] = updated;
    return updated;
  }

  async deleteResource(resourceId: string): Promise<void> {
    this.state.resources = this.state.resources.filter((r) => r.resource_id !== resourceId);
  }

  async probeResourceInline(_command: P.ProbeInlineCommand): Promise<C.ProbeResult> {
    return { status: "ok", message: "Inline probe succeeded", latency_ms: 12, details: {} };
  }

  async probeResourceSaved(_resourceId: string): Promise<C.ProbeResult> {
    return { status: "ok", message: "Saved resource probe succeeded", latency_ms: 14, details: {} };
  }

  async listPrograms(): Promise<C.ProgramDraft[]> {
    return [...this.state.programs];
  }

  async getProgram(programId: string): Promise<C.ProgramDraft> {
    const found = this.state.programs.find((p) => p.program_id === programId);
    if (!found) throw new Error(`Program ${programId} not found`);
    return found;
  }

  async createProgram(command: P.CreateProgramCommand): Promise<C.ProgramDraft> {
    const created: C.ProgramDraft = {
      program_id: this.state.nextUuid(),
      owner_id: "user:local",
      name: command.name,
      coordinator_key: command.coordinator_key,
      config: { ...command.config },
      version: 1,
      latest_revision: null,
      updated_at: new Date().toISOString(),
    };
    this.state.programs.unshift(created);
    return created;
  }

  async updateProgram(programId: string, command: P.UpdateProgramCommand): Promise<C.ProgramDraft> {
    const idx = this.state.programs.findIndex((p) => p.program_id === programId);
    if (idx < 0) throw new Error(`Program ${programId} not found`);
    const prev = this.state.programs[idx]!;
    const updated: C.ProgramDraft = {
      ...prev,
      name: command.name ?? prev.name,
      config: { ...command.config },
      version: prev.version + 1,
      updated_at: new Date().toISOString(),
    };
    this.state.programs[idx] = updated;
    return updated;
  }

  async deleteProgram(programId: string): Promise<void> {
    this.state.programs = this.state.programs.filter((p) => p.program_id !== programId);
  }

  async publishProgram(programId: string): Promise<C.StoredRevision> {
    const draft = await this.getProgram(programId);
    const nextRev = (draft.latest_revision ?? 0) + 1;
    const digest = `${this.state.seq++}`.padStart(64, "a");
    const rev: C.StoredRevision = {
      program_id: draft.program_id,
      revision: nextRev,
      owner_id: draft.owner_id,
      name: draft.name,
      coordinator_key: draft.coordinator_key,
      config: { ...draft.config },
      manifest: {},
      content_digest: digest,
      published_at: new Date().toISOString(),
    };
    this.state.revisions.push(rev);
    draft.latest_revision = nextRev;
    this.state.driftByKey.delete(`${programId}@${nextRev}`);
    return rev;
  }

  republishProgram(programId: string): Promise<C.StoredRevision> {
    return this.publishProgram(programId);
  }

  async adoptChildRevision(programId: string): Promise<C.ProgramDraft> {
    const draft = await this.getProgram(programId);
    draft.version += 1;
    return draft;
  }

  async listRevisions(programId: string): Promise<C.StoredRevision[]> {
    return this.state.revisions.filter((r) => r.program_id === programId);
  }

  async getRevision(programId: string, revision: number): Promise<C.StoredRevision> {
    const found = this.state.revisions.find(
      (r) => r.program_id === programId && r.revision === revision,
    );
    if (!found) throw new Error(`Revision ${programId}@${revision} not found`);
    return found;
  }

  async getDrift(programId: string, revision: number): Promise<C.DriftReport> {
    return (
      this.state.driftByKey.get(`${programId}@${revision}`) ?? {
        program_id: programId,
        revision,
        has_drift: false,
        has_breaking_drift: false,
        items: [],
      }
    );
  }

  async listOAuthApps(): Promise<C.OAuthAppView[]> {
    return [...this.state.oauthApps];
  }

  async listConnections(providerKey?: string): Promise<C.ConnectionView[]> {
    return providerKey
      ? this.state.connections.filter((c) => c.provider_key === providerKey)
      : [...this.state.connections];
  }

  async startOAuth(command: P.StartOAuthCommand): Promise<C.OAuthStartResult> {
    const state = `oauth_state_${this.state.seq++}_${"x".repeat(16)}`;
    return {
      provider_key: command.provider_key,
      authorize_url: `https://idp.example.test/authorize?state=${state}`,
      state,
      expires_at_epoch_ms: Date.now() + 300_000,
    };
  }

  async completeOAuth(command: P.CompleteOAuthCommand): Promise<C.ConnectionView> {
    const now = Date.now();
    const created: C.ConnectionView = {
      connection_id: this.state.nextUuid(),
      tenant_id: "default",
      owner_id: "user:local",
      provider_key: this.state.oauthApps[0]?.provider_key ?? "jira",
      display_name: `Connected (${command.code})`,
      status: "active",
      scopes: this.state.oauthApps[0]?.default_scopes ?? [],
      grant_version: 1,
      rotation_generation: 0,
      access_token_expires_at_epoch_ms: now + 3_600_000,
      metadata: {},
      created_at_epoch_ms: now,
      updated_at_epoch_ms: now,
      reauth_reason: null,
    };
    this.state.connections.unshift(created);
    return created;
  }

  async revokeConnection(connectionId: string): Promise<C.ConnectionView> {
    const conn = this.state.connections.find((c) => c.connection_id === connectionId);
    if (!conn) throw new Error(`Connection ${connectionId} not found`);
    conn.status = "revoked";
    return { ...conn };
  }

  async deleteConnection(connectionId: string): Promise<void> {
    this.state.connections = this.state.connections.filter((c) => c.connection_id !== connectionId);
  }

  listAdmissions = (params?: { programId?: string; limit?: number; offset?: number }) =>
    this.runtime.listAdmissions(params);
  admitExecution = (cmd: P.CreateAdmissionCommand) => this.runtime.admitExecution(cmd);
  getAdmission = (id: string) => this.runtime.getAdmission(id);
  executeAdmission = (id: string, cmd: P.ExecuteAdmissionCommand) =>
    this.runtime.executeAdmission(id, cmd);
  listExecutionOccurrences = (id: string, after?: number, limit?: number) =>
    this.runtime.listExecutionOccurrences(id, after, limit);
  listExecutionEvents = (id: string, after?: number, limit?: number) =>
    this.runtime.listExecutionEvents(id, after, limit);
  listBudgetScopes = (rootId: string) => this.runtime.listBudgetScopes(rootId);
  listExecutionApprovals = (id: string, pendingOnly?: boolean) =>
    this.runtime.listExecutionApprovals(id, pendingOnly);
  resolveExecutionApproval = (id: string, aprId: string, cmd: P.ResolveApprovalCommand) =>
    this.runtime.resolveExecutionApproval(id, aprId, cmd);
  listReviewInbox = () => this.runtime.listReviewInbox();
  listExecutionReviews = (rootId: string) => this.runtime.listExecutionReviews(rootId);
  respondToReview = (id: string, cmd: P.SubmitReviewCommand) =>
    this.runtime.respondToReview(id, cmd);
  listSubscriptions = () => this.runtime.listSubscriptions();
  createSubscription = (cmd: P.CreateSubscriptionCommand) => this.runtime.createSubscription(cmd);
  updateSubscriptionStatus = (id: string, status: C.SubscriptionStatus) =>
    this.runtime.updateSubscriptionStatus(id, status);
  deleteSubscription = (id: string) => this.runtime.deleteSubscription(id);
  dispatchSubscription = (id: string, cmd: P.DispatchSubscriptionCommand) =>
    this.runtime.dispatchSubscription(id, cmd);
  listExecutionProfiles = async (): Promise<C.ExecutionProfileList> => ({
    default_profile: "k8s-sandbox",
    profiles: [
      {
        name: "k8s-sandbox",
        runner_type: "k8s",
        placement: "sandboxed",
        is_default: true,
        supports_retained_environments: true,
        description: "Kubernetes sandboxed runner",
      },
      {
        name: "trusted-worker",
        runner_type: "thread",
        placement: "trusted",
        is_default: false,
        supports_retained_environments: false,
        description: "In-process trusted worker",
      },
    ],
  });
}
