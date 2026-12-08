import assert from "node:assert/strict";
import { ControlPlaneClient, ControlPlaneApiError } from "../client/src/adapters";

interface RecordedRequest {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: string | null;
}

export default async function verifyContracts(): Promise<void> {
  const recorded: RecordedRequest[] = [];
  const sampleUuid = "11111111-1111-4111-8111-111111111111";
  const nowIso = "2026-12-06T20:00:00Z";
  const digest = "a".repeat(64);

  const mockFetch: typeof fetch = async (input, init) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    const headers = (init?.headers ?? {}) as Record<string, string>;
    const body = typeof init?.body === "string" ? init.body : null;
    recorded.push({ method, url, headers, body });

    const jsonResponse = (data: unknown, status = 200): Response =>
      new Response(JSON.stringify(data), {
        status,
        headers: { "Content-Type": "application/json" },
      });

    if (url.endsWith("/api/callables?contract=web.fetch%401&kind=program")) {
      return jsonResponse([]);
    }
    if (url.endsWith("/api/resources/types")) {
      return jsonResponse([
        {
          key: "auth.bearer@1",
          provides: ["lumora.http_auth@1"],
          config_schema: { type: "object", properties: {} },
          ref_fields: [],
          host_ports: [],
          supports_probe: true,
          title: "Bearer Auth",
          description: "",
          plugin_key: "lumora.auth",
          trust_tier: "trusted_code",
        },
      ]);
    }
    if (url.endsWith("/api/resources?provides=lumora.http_auth%401")) {
      return jsonResponse({ resources: [], total: 0, offset: 0, limit: 50 });
    }
    if (url.endsWith("/api/resources/probe") && method === "POST") {
      return jsonResponse({ status: "ok", message: "reachable", latency_ms: 9, details: {} });
    }
    if (url.endsWith("/api/admissions") && method === "GET") {
      return jsonResponse([
        {
          admission: {
            schema_version: "lumora.admission_record@1",
            admission_id: sampleUuid,
            root_execution_id: "exec-1",
            execution_id: "exec-1",
            parent_execution_id: null,
            tenant_id: "default",
            principal_id: "user:alice",
            program_owner_id: "user:alice",
            program_id: sampleUuid,
            program_revision: 1,
            manifest_digest: digest,
            policy_digest: digest,
            placement: "trusted",
            remote_execution: false,
            grants: [],
            budget: null,
            work_limits: null,
            idempotency_key: null,
            request_fingerprint: digest,
            admitted_at_epoch_ms: 1700000000000,
            record_digest: digest,
          },
          status: "completed",
          error_message: null,
          budget_summary: {
            scope_id: "root_1",
            spent_microusd: 1500,
            reserved_microusd: 0,
            max_cost_microusd: 100000,
            spent_tokens: 42,
            reserved_tokens: 0,
            max_tokens: 1000,
            overrun_microusd: 0,
            overrun_tokens: 0,
            deadline_epoch_ms: null,
            exhausted: false,
            exhaustion_mode: "fail_fast",
          },
        },
      ]);
    }
    if (url.endsWith("/api/admissions/exec-1/execute") && method === "POST") {
      return jsonResponse({
        execution_id: "exec-1",
        root_execution_id: "exec-1",
        status: "completed",
        output: { ok: true },
        occurrences: 2,
      });
    }
    if (url.endsWith("/api/admissions/exec-1/approvals?pending_only=true")) {
      return jsonResponse([
        {
          execution_id: "exec-1",
          token_id: "tok-1",
          call_key: "s1#1",
          attempt: 1,
          operation_key: "shell.exec@1",
          approval_id: "apr-1",
          status: "pending",
          request: { action: "deploy", summary: "Deploy build", arguments: {} },
          decision: null,
        },
      ]);
    }
    if (url.endsWith("/api/admissions/exec-1/approvals/apr-1/resolve") && method === "POST") {
      assert.ok(body && JSON.parse(body).token_id === "tok-1");
      return jsonResponse({
        execution_id: "exec-1",
        approval_id: "apr-1",
        decision: { approved: true, reason: "OK", actor_id: "user:alice", superseded: false },
      });
    }
    if (url.endsWith("/api/executions/exec-1/occurrences?after_cursor=1&limit=50")) {
      return jsonResponse({
        execution_id: "exec-1",
        items: [],
        next_cursor: null,
        total: 1,
        has_more: false,
      });
    }
    if (url.endsWith("/api/executions/exec-1/events?after_cursor=0&limit=200")) {
      return jsonResponse({
        execution_id: "exec-1",
        events: [
          {
            cursor: 1,
            execution_id: "exec-1",
            occurrence_key: "s1#1",
            call_key: "s1#1",
            event_type: "tok",
            delivery: "delta",
            payload: { chunk: "a" },
            emitted_epoch_ms: 1700000000100,
          },
        ],
        base_cursor: 1,
        next_cursor: 1,
        has_more: false,
        gap_detected: false,
      });
    }
    if (url.endsWith(`/api/programs/${sampleUuid}/revisions/1`) && method === "GET") {
      return jsonResponse({
        program_id: sampleUuid,
        revision: 1,
        owner_id: "user:alice",
        name: "Demo",
        coordinator_key: "lumora.graph@1",
        config: { entry_steps: [], steps: [] },
        manifest: {},
        content_digest: digest,
        published_at: nowIso,
      });
    }
    if (url.endsWith("/api/programs") && method === "POST") {
      return jsonResponse(
        {
          program_id: sampleUuid,
          owner_id: "user:alice",
          name: "Demo",
          coordinator_key: "lumora.graph@1",
          config: {},
          version: 1,
          latest_revision: null,
          updated_at: nowIso,
        },
        201,
      );
    }
    if (url.endsWith("/api/execution-profiles") && method === "GET") {
      return jsonResponse({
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
        ],
      });
    }
    return jsonResponse({ detail: `Unhandled ${method} ${url}` }, 404);
  };

  const client = new ControlPlaneClient({
    baseUrl: "http://127.0.0.1:8000",
    getAuthHeaders: () => ({ Authorization: "Bearer desktop-token" }),
    fetchImpl: mockFetch,
  });

  await client.listCallables({ contract: "web.fetch@1", kind: "program" });
  const types = await client.listResourceTypes();
  assert.equal(types[0]?.key, "auth.bearer@1");
  await client.listResources({ provides: "lumora.http_auth@1" });
  const probe = await client.probeResourceInline({ type: "auth.bearer@1", config: {} });
  assert.equal(probe.status, "ok");

  const admissions = await client.listAdmissions();
  assert.equal(admissions.length, 1);
  assert.equal(admissions[0]?.budget_summary?.spent_microusd, 1500);

  const run = await client.executeAdmission("exec-1", { input_data: { text: "go" }, wait: false });
  assert.equal(run.occurrences, 2);

  const approvals = await client.listExecutionApprovals("exec-1", true);
  assert.equal(approvals[0]?.approval_id, "apr-1");

  const resolved = await client.resolveExecutionApproval("exec-1", "apr-1", {
    approved: true,
    reason: "OK",
    token_id: "tok-1",
  });
  assert.equal(resolved.decision.approved, true);

  const occPage = await client.listExecutionOccurrences("exec-1", 1, 50);
  assert.equal(occPage.total, 1);

  const evPage = await client.listExecutionEvents("exec-1", 0, 200);
  assert.equal(evPage.events[0]?.delivery, "delta");

  const pinnedRev = await client.getRevision(sampleUuid, 1);
  assert.equal(pinnedRev.revision, 1);

  const prog = await client.createProgram({
    name: "Demo",
    coordinator_key: "lumora.graph@1",
    config: {},
  });
  assert.equal(prog.program_id, sampleUuid);

  const profList = await client.listExecutionProfiles();
  assert.equal(profList.default_profile, "k8s-sandbox");
  assert.equal(profList.profiles[0]?.supports_retained_environments, true);

  assert.equal(recorded[0]?.url, "http://127.0.0.1:8000/api/callables?contract=web.fetch%401&kind=program");
  assert.equal(recorded[0]?.headers.Authorization, "Bearer desktop-token");

  await assert.rejects(
    () => client.getProgram(sampleUuid),
    (err: unknown) => err instanceof ControlPlaneApiError && err.status === 404,
  );

  console.log(`Verified ${recorded.length} typed v4 ControlPlaneClient API contracts.`);
}
