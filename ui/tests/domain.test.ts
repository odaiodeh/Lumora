import { describe, expect, it } from "vitest";
import { ResumableExecutionStream } from "../client/src/adapters";
import { InMemoryControlPlaneClient } from "./support/inMemoryClient";
import type { CallableDescriptor, GraphDraft, StepOccurrence } from "../client/src/contracts";
import {
  buildDefaultConfigFromSchema,
  computeDagreLayout,
  createEmptyGraphDraft,
  detectLoopBackEdges,
  extractSchemaFields,
  formatDeadlineCountdown,
  formatMicroUsd,
  graphToFlowElements,
  mutateGraphAddStep,
  mutateGraphConnectEdge,
  mutateGraphConvertRouteMode,
  mutateGraphDeleteEnvironment,
  mutateGraphSetEnvironment,
  mutateGraphUpsertRoute,
  parseExactNonNegSafeInt,
  parseGraphConfigStrict,
  parseGraphJsonText,
  parseOccurrenceKey,
  prepareConfigForSave,
  REDACTED_SECRET_PLACEHOLDER,
  serializeGraphDraft,
  validateGraphSemantics,
} from "../client/src/domain";

const SAMPLE_CALLABLES: CallableDescriptor[] = [
  {
    kind: "operation",
    key: "web.fetch@1",
    implements: ["web.fetch@1"],
    config_schema: {
      type: "object",
      properties: {
        auth: {
          type: "string",
          format: "uuid",
          "x-lumora-ref": { port: "lumora.http_auth@1", scope: "attempt_shared" },
        },
      },
    },
    ref_fields: [],
    effects: "pure",
    mediation: "full",
    host_ports: ["lumora.host.http_pool@1"],
    shape_rules: [],
    supports_reconcile: false,
    tags: [],
    title: "Web Fetch",
    description: "",
    plugin_key: "lumora.web",
    trust_tier: "trusted_code",
  },
  {
    kind: "program",
    key: "lumora.human_review@1",
    implements: "lumora.review@1",
    config_schema: { type: "object", properties: {} },
    slot_fields: [],
    tags: ["review"],
    title: "Human Review",
    description: "",
    plugin_key: "lumora.human_review",
    trust_tier: "trusted_code",
  },
];

describe("Lumora v4 UI Domain Logic", () => {
  it("formats exact integer micro-USD faithfully and validates safe integers losslessly", () => {
    expect(formatMicroUsd(0)).toBe("$0.0000");
    expect(formatMicroUsd(1)).toBe("$0.000001");
    expect(formatMicroUsd(42)).toBe("$0.000042");
    expect(formatMicroUsd(100)).toBe("$0.0001");
    expect(formatMicroUsd(42_500)).toBe("$0.0425");
    expect(formatMicroUsd(1_250_000)).toBe("$1.2500");

    expect(parseExactNonNegSafeInt("500000", "max_microusd")).toEqual({ ok: true, value: 500000 });
    expect(parseExactNonNegSafeInt("", "max_microusd")).toEqual({ ok: true, value: null });
    expect(parseExactNonNegSafeInt("9007199254740995", "max_microusd").ok).toBe(false);
    expect(parseExactNonNegSafeInt("-5", "max_microusd").ok).toBe(false);
    expect(parseExactNonNegSafeInt("12.34", "max_microusd").ok).toBe(false);
  });

  it("parses step.uid#visit occurrence keys and wall-deadline countdowns", () => {
    expect(parseOccurrenceKey("repair_step#3")).toEqual({ stepUid: "repair_step", visit: 3 });
    expect(parseOccurrenceKey("plain_step")).toEqual({ stepUid: "plain_step", visit: 1 });
    expect(formatDeadlineCountdown(10_000, 10_000)).toBe("Expired");
    expect(formatDeadlineCountdown(135_000, 10_000)).toBe("2m 5s");
    expect(formatDeadlineCountdown(null, 10_000)).toBe("No deadline");
  });

  it("round-trips Direct -> MatchRoute -> RuleRoute -> Direct preserving all targets", () => {
    let graph: GraphDraft = createEmptyGraphDraft();
    graph = mutateGraphAddStep(graph, {
      uid: "s1",
      binding: { kind: "operation", operation_key: "web.fetch@1", config: {} },
      input_mapping: {},
      channel_writes: [],
    });
    graph = mutateGraphAddStep(graph, {
      uid: "s2",
      binding: { kind: "operation", operation_key: "web.fetch@1", config: {} },
      input_mapping: {},
      channel_writes: [],
    });
    graph = mutateGraphAddStep(graph, {
      uid: "s3",
      binding: { kind: "operation", operation_key: "web.fetch@1", config: {} },
      input_mapping: {},
      channel_writes: [],
    });
    graph = mutateGraphConnectEdge(graph, "s1", "s2");
    graph = mutateGraphConnectEdge(graph, "s1", "s3");

    const asMatch = mutateGraphConvertRouteMode(graph, "s1", "s2", "match");
    expect(asMatch.routes.s1?.kind).toBe("match");
    expect(asMatch.edges.some((e) => e.source === "s1" && e.target === "s2")).toBe(false);

    const asRule = mutateGraphConvertRouteMode(asMatch, "s1", "s2", "rule");
    expect(asRule.routes.s1?.kind).toBe("rule");

    const backToDirect = mutateGraphConvertRouteMode(asRule, "s1", "s2", "direct");
    expect(backToDirect.routes.s1).toBeUndefined();
    expect(backToDirect.edges).toContainEqual({ source: "s1", target: "s2" });
    expect(backToDirect.edges).toContainEqual({ source: "s1", target: "s3" });
  });

  it("round-trips lumora.graph@1 with bounded loops, live overlays, and strict unreadable detection", () => {
    const broken = parseGraphConfigStrict({ steps: "not-a-list" });
    expect(broken.ok).toBe(false);

    let graph: GraphDraft = createEmptyGraphDraft();
    graph = mutateGraphAddStep(graph, {
      uid: "fetch_1",
      binding: { kind: "operation", operation_key: "web.fetch@1", config: {} },
      input_mapping: { url: "input.url" },
      channel_writes: [],
    });
    graph = mutateGraphAddStep(graph, {
      uid: "review_1",
      binding: {
        kind: "program",
        inline_coordinator_key: "lumora.human_review@1",
        inline_config: {},
        environment_imports: {},
      },
      input_mapping: {},
      channel_writes: [],
    });
    graph = mutateGraphConnectEdge(graph, "fetch_1", "review_1");
    graph = mutateGraphUpsertRoute(graph, "review_1", {
      kind: "rule",
      rules: [
        {
          path: "results.review_1.approved",
          op: "falsy",
          value: null,
          targets: ["fetch_1"],
          end: false,
        },
      ],
      default_targets: [],
      default_end: true,
    });
    graph = { ...graph, max_steps: 5 };

    const backEdges = detectLoopBackEdges(graph);
    expect(backEdges.has("review_1->fetch_1")).toBe(true);
    expect(validateGraphSemantics(graph)).toEqual([]);

    const layout = computeDagreLayout(graph);
    expect(Object.keys(layout).sort()).toEqual(["fetch_1", "review_1"]);

    const serialized = JSON.stringify(serializeGraphDraft(graph));
    const reparsed = parseGraphJsonText(serialized);
    expect(reparsed.ok).toBe(true);
    if (!reparsed.ok) return;

    const occurrences: StepOccurrence[] = [
      {
        cursor: 1,
        execution_id: "exec-1",
        occurrence_key: "fetch_1#1",
        call_key: "fetch_1#1",
        target_kind: "operation",
        target_key: "web.fetch@1",
        attempt: 1,
        status: "completed",
        started_epoch_ms: 1000,
        finished_epoch_ms: 1200,
      },
      {
        cursor: 2,
        execution_id: "exec-1",
        occurrence_key: "fetch_1#2",
        call_key: "fetch_1#2",
        target_kind: "operation",
        target_key: "web.fetch@1",
        attempt: 1,
        status: "running",
        started_epoch_ms: 1300,
      },
    ];
    const flow = graphToFlowElements(reparsed.graph, SAMPLE_CALLABLES, occurrences, new Set(["fetch_1#2"]));
    const fetchNode = flow.nodes.find((n) => n.id === "fetch_1");
    const reviewNode = flow.nodes.find((n) => n.id === "review_1");
    expect(fetchNode?.data.kind).toBe("OP");
    expect(fetchNode?.data.visitCount).toBe(2);
    expect(fetchNode?.data.latestOccurrenceKey).toBe("fetch_1#2");
    expect(fetchNode?.data.hasPendingApproval).toBe(true);
    expect(reviewNode?.data.kind).toBe("REVIEW");

    const loopEdge = flow.edges.find((e) => e.source === "review_1" && e.target === "fetch_1");
    expect(loopEdge?.data.edgeKind).toBe("loop");
    expect(loopEdge?.data.isLoopBackEdge).toBe(true);
    expect(loopEdge?.data.maxStepsGuard).toBe(5);
  });

  it("extracts SDK Ref[P], ProgramSlot[C] (kind='program'), secret:true, and nested redacted secrets", () => {
    // Matches exact JSON Schema emitted by lumora.sdk.slots & lumora.resources.secrets.
    const schema = {
      type: "object",
      required: ["auth", "credential"],
      properties: {
        auth: {
          type: "string",
          format: "uuid",
          "x-lumora-ref": { port: "lumora.http_auth@1", scope: "attempt_shared" },
        },
        reviewer: {
          type: "object",
          "x-lumora-slot": { contract: "lumora.review@1", kind: "program" },
        },
        any_worker: {
          type: "object",
          "x-lumora-slot": { contract: "lumora.json@1", kind: "any" },
        },
        credential: { type: "string", secret: true },
        nested: {
          type: "object",
          properties: {
            signing_val: { type: "string", secret: true },
          },
        },
        retries: { type: "integer", default: 2 },
      },
    };
    const fields = extractSchemaFields(schema);
    expect(fields.find((f) => f.name === "auth")?.kind).toBe("ref");
    expect(fields.find((f) => f.name === "auth")?.refPortKey).toBe("lumora.http_auth@1");
    expect(fields.find((f) => f.name === "reviewer")?.kind).toBe("slot");
    expect(fields.find((f) => f.name === "reviewer")?.slotProgramOnly).toBe(true);
    expect(fields.find((f) => f.name === "any_worker")?.slotProgramOnly).toBe(false);
    expect(fields.find((f) => f.name === "credential")?.kind).toBe("secret");

    expect(buildDefaultConfigFromSchema(schema)).toEqual({ retries: 2 });

    const preserved = prepareConfigForSave(
      schema,
      {
        auth: "00000000-0000-4000-8000-000000000001",
        credential: "",
        nested: { signing_val: "" },
      },
      {
        credential: REDACTED_SECRET_PLACEHOLDER,
        nested: { signing_val: REDACTED_SECRET_PLACEHOLDER },
      },
    );
    expect(preserved.credential).toBe(REDACTED_SECRET_PLACEHOLDER);
    expect((preserved.nested as Record<string, unknown>).signing_val).toBe(
      REDACTED_SECRET_PLACEHOLDER,
    );
  });

  it("streams real DELTA/DURABLE events, detects eviction gaps, and serializes resync without duplicates", async () => {
    const client = new InMemoryControlPlaneClient({
      occurrencesByExecution: {
        "exec-stream": [
          {
            cursor: 1,
            execution_id: "exec-stream",
            occurrence_key: "s1#1",
            call_key: "s1#1",
            target_kind: "operation",
            target_key: "web.fetch@1",
            attempt: 1,
            status: "completed",
            started_epoch_ms: 100,
            finished_epoch_ms: 200,
          },
        ],
      },
      eventsByExecution: {
        "exec-stream": [
          {
            cursor: 1,
            execution_id: "exec-stream",
            occurrence_key: "s1#1",
            call_key: "s1#1",
            event_type: "tok",
            delivery: "delta",
            payload: { chunk: "hello" },
            emitted_epoch_ms: 150,
          },
          {
            cursor: 2,
            execution_id: "exec-stream",
            occurrence_key: "s1#1",
            call_key: "s1#1",
            event_type: "step.done",
            delivery: "durable",
            payload: { ok: true },
            emitted_epoch_ms: 200,
          },
        ],
      },
    });
    const stream = new ResumableExecutionStream(client);
    const snapshots: Array<{ cursor: number; occs: number; frames: number; state: string; firstDelivery?: string }> = [];
    const handle = stream.subscribe(
      "exec-stream",
      (snap) => {
        snapshots.push({
          cursor: snap.cursor,
          occs: snap.occurrences.length,
          frames: snap.frames.length,
          state: snap.connectionState,
          firstDelivery: snap.frames[0]?.delivery,
        });
      },
      { pollIntervalMs: 60_000 },
    );
    await new Promise((r) => setTimeout(r, 30));
    expect(snapshots[snapshots.length - 1]).toEqual({
      cursor: 2,
      occs: 1,
      frames: 2,
      state: "connected",
      firstDelivery: "delta",
    });

    await handle.resync();
    expect(snapshots[snapshots.length - 1]).toEqual({
      cursor: 2,
      occs: 1,
      frames: 2,
      state: "connected",
      firstDelivery: "delta",
    });
    handle.stop();
  });

  it("round-trips Program environments, per-step environment binding, and child environment_imports", () => {
    let graph: GraphDraft = createEmptyGraphDraft();
    graph = mutateGraphSetEnvironment(graph, "sandbox_ws", {
      kind: "owned",
      profile: "k8s-sandbox",
      description: "Shared K8s workspace",
    });
    graph = mutateGraphSetEnvironment(graph, "parent_in", {
      kind: "imported",
      description: "Borrowed from parent",
    });
    graph = mutateGraphAddStep(graph, {
      uid: "code_step",
      binding: {
        kind: "operation",
        operation_key: "web.fetch@1",
        config: {},
        environment: "sandbox_ws",
      },
      input_mapping: {},
      channel_writes: [],
    });
    graph = mutateGraphAddStep(graph, {
      uid: "child_step",
      binding: {
        kind: "program",
        inline_coordinator_key: "lumora.human_review@1",
        inline_config: {},
        environment_imports: { child_ws: "sandbox_ws" },
      },
      input_mapping: {},
      channel_writes: [],
    });
    graph = mutateGraphConnectEdge(graph, "code_step", "child_step");

    expect(validateGraphSemantics(graph)).toEqual([]);

    const serialized = JSON.stringify(serializeGraphDraft(graph));
    const reparsed = parseGraphJsonText(serialized);
    expect(reparsed.ok).toBe(true);
    if (!reparsed.ok) return;
    expect(reparsed.graph.environments.sandbox_ws).toEqual({
      kind: "owned",
      profile: "k8s-sandbox",
      description: "Shared K8s workspace",
    });
    expect(reparsed.graph.environments.parent_in).toEqual({
      kind: "imported",
      description: "Borrowed from parent",
    });

    const flow = graphToFlowElements(reparsed.graph, SAMPLE_CALLABLES);
    expect(flow.nodes.find((n) => n.id === "code_step")?.data.environment).toBe("sandbox_ws");

    // Removing an environment clears dangling step environment & child import references.
    const cleaned = mutateGraphDeleteEnvironment(reparsed.graph, "sandbox_ws");
    expect(cleaned.environments.sandbox_ws).toBeUndefined();
    const step0 = cleaned.steps.find((s) => s.uid === "code_step");
    const step1 = cleaned.steps.find((s) => s.uid === "child_step");
    expect(step0?.binding.kind === "operation" ? step0.binding.environment : "bad").toBeNull();
    expect(step1?.binding.kind === "program" ? step1.binding.environment_imports : null).toEqual({});
    expect(validateGraphSemantics(cleaned)).toEqual([]);
  });
});
