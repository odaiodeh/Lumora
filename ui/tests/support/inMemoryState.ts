import type * as C from "../../client/src/contracts";

export interface InMemorySeed {
  callables?: C.CallableDescriptor[];
  resourceTypes?: C.ResourceDescriptor[];
  resources?: C.ResourceView[];
  programs?: C.ProgramDraft[];
  revisions?: C.StoredRevision[];
  driftByKey?: Record<string, C.DriftReport>;
  oauthApps?: C.OAuthAppView[];
  connections?: C.ConnectionView[];
  admissions?: C.AdmissionSummary[];
  occurrencesByExecution?: Record<string, C.StepOccurrence[]>;
  eventsByExecution?: Record<string, C.ExecutionEventRecord[]>;
  budgetScopesByRoot?: Record<string, C.BudgetScopeSnapshot[]>;
  approvalsByExecution?: Record<string, C.ExecutionApproval[]>;
  reviews?: C.ReviewRecord[];
  subscriptions?: C.SubscriptionView[];
}

export class InMemoryState {
  seq = 1;
  callables: C.CallableDescriptor[];
  resourceTypes: C.ResourceDescriptor[];
  resources: C.ResourceView[];
  programs: C.ProgramDraft[];
  revisions: C.StoredRevision[];
  driftByKey: Map<string, C.DriftReport>;
  oauthApps: C.OAuthAppView[];
  connections: C.ConnectionView[];
  admissions: C.AdmissionSummary[];
  occurrencesByExecution: Map<string, C.StepOccurrence[]>;
  eventsByExecution: Map<string, C.ExecutionEventRecord[]>;
  budgetScopesByRoot: Map<string, C.BudgetScopeSnapshot[]>;
  approvalsByExecution: Map<string, C.ExecutionApproval[]>;
  reviews: C.ReviewRecord[];
  subscriptions: C.SubscriptionView[];

  constructor(seed: InMemorySeed = {}) {
    this.callables = [...(seed.callables ?? [])];
    this.resourceTypes = [...(seed.resourceTypes ?? [])];
    this.resources = [...(seed.resources ?? [])];
    this.programs = [...(seed.programs ?? [])];
    this.revisions = [...(seed.revisions ?? [])];
    this.driftByKey = new Map(Object.entries(seed.driftByKey ?? {}));
    this.oauthApps = [...(seed.oauthApps ?? [])];
    this.connections = [...(seed.connections ?? [])];
    this.admissions = [...(seed.admissions ?? [])];
    this.occurrencesByExecution = new Map(Object.entries(seed.occurrencesByExecution ?? {}));
    this.eventsByExecution = new Map(Object.entries(seed.eventsByExecution ?? {}));
    this.budgetScopesByRoot = new Map(Object.entries(seed.budgetScopesByRoot ?? {}));
    this.approvalsByExecution = new Map(Object.entries(seed.approvalsByExecution ?? {}));
    this.reviews = [...(seed.reviews ?? [])];
    this.subscriptions = [...(seed.subscriptions ?? [])];
  }

  nextUuid(): string {
    const hex = (this.seq++).toString(16).padStart(12, "0");
    return `00000000-0000-4000-8000-${hex}`;
  }
}
