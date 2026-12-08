/**
 * Real headless Google Chrome E2E verification against the rebuilt production UI
 * served over the live Lumora v4 FastAPI Control Plane.
 */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(HERE, "..", "..", "..");
const PORT = 8765;
const BASE_URL = `http://127.0.0.1:${PORT}`;
const CHROME_PATH = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";

async function waitForServer(url, timeoutMs = 15000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    try {
      const res = await fetch(`${url}/api/resources/types`);
      if (res.ok) return;
    } catch {
      // Wait for uvicorn startup
    }
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error(`Timed out waiting for live Control Plane at ${url}`);
}

async function runE2E() {
  const pythonBin = path.join(REPO_ROOT, ".venv", "bin", "python");
  const serverScript = path.join(HERE, "live_control_plane_server.py");
  const server = spawn(pythonBin, [serverScript, String(PORT)], {
    cwd: REPO_ROOT,
    stdio: ["ignore", "pipe", "pipe"],
  });

  let serverLogs = "";
  server.stderr.on("data", (chunk) => {
    serverLogs += chunk.toString();
  });

  let browser;
  try {
    await waitForServer(BASE_URL);
    browser = await chromium.launch({
      executablePath: CHROME_PATH,
      headless: true,
      args: ["--no-sandbox"],
    });
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    const page = await context.newPage();

    const pageErrors = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await page.goto(BASE_URL, { waitUntil: "networkidle" });

    // 1. Library -> Resources: create Endpoint + inline .probe() + dependent Ref[P] Resource
    await page.getByTestId("rail-library").click();
    await page.getByTestId("library-tab-resources").click();
    await page.getByLabel("Resource Type").selectOption("e2e.endpoint@1");
    await page.getByLabel("Name", { exact: true }).fill("Primary Endpoint");
    await page.getByTestId("probe-resource-btn").click();
    await page.getByTestId("probe-result-card").waitFor();
    const probeText = await page.getByTestId("probe-result-card").innerText();
    assert.match(probeText, /probe:\s*ok/i);
    assert.match(probeText, /11ms/i);
    await page.getByTestId("save-resource-btn").click();
    await page.getByTestId("resource-row-Primary Endpoint").waitFor();

    // Create second Resource referencing the first via schema-driven Ref[P] dropdown
    await page.getByTestId("new-resource-btn").click();
    await page.getByLabel("Resource Type").selectOption("e2e.client@1");
    await page.getByLabel("Name", { exact: true }).fill("Dependent Client");
    const refSelect = page.getByLabel("Endpoint Resource");
    const firstOptionVal = await refSelect.locator("option").nth(1).getAttribute("value");
    assert.ok(firstOptionVal, "Expected Ref[P] picker to populate Primary Endpoint UUID");
    await refSelect.selectOption(firstOptionVal);
    await page.getByTestId("save-resource-btn").click();
    await page.getByTestId("resource-row-Dependent Client").waitFor();
    console.log("  [PASS] Journey 1: Schema-driven Resource + Ref[P] picker + inline .probe()");

    // 2. Library -> My Connections: OAuth 3LO Connect + Revoke
    await page.getByTestId("library-tab-connections").click();
    await page.getByTestId("connect-oauth-jira").click();
    await page.getByTestId("oauth-callback-panel").waitFor();
    await page.getByTestId("oauth-code-input").fill("e2e-auth-code-42");
    await page.getByTestId("complete-oauth-btn").click();
    await page.getByTestId("connection-row-jira").waitFor();
    const connText = await page.getByTestId("connection-row-jira").innerText();
    assert.match(connText, /CONNECTED/);
    console.log("  [PASS] Journey 2: OAuth 3LO Connect state (CONNECTED)");

    // 3. Studio: Author lumora.graph@1 with CallStep + RuleRoute loop + Visual/JSON toggle + Publish + Drift/Republish
    await page.getByTestId("rail-studio").click();
    await page.getByTestId("new-graph-program-btn").click();
    await page.getByTestId("add-step-btn").click();
    await page.getByTestId("pick-callable-e2e.echo@1").click();
    await page.getByTestId("callstep-node-echo_1").waitFor();
    await page.getByTestId("shaperule-inspector").waitFor();
    const shapeText = await page.getByTestId("shaperule-inspector").innerText();
    assert.match(shapeText, /e2e\.echo@1/);

    // Bind Ref[P] resource on step via JSON Draft two-way sync + RuleRoute bounded loop
    await page.getByTestId("studio-mode-json").click();
    const jsonEditor = page.getByTestId("json-draft-editor");
    const graphPayload = {
      entry_steps: ["echo_1"],
      steps: [
        {
          uid: "echo_1",
          binding: {
            kind: "operation",
            operation_key: "e2e.echo@1",
            config: { prefix: "studio", endpoint: firstOptionVal, require_approval: true },
          },
          input_mapping: { text: "input.text" },
          channel_writes: [],
        },
      ],
      edges: [],
      routes: {
        echo_1: {
          kind: "rule",
          rules: [
            {
              path: "results.echo_1.done",
              op: "falsy",
              value: null,
              targets: ["echo_1"],
              end: false,
            },
          ],
          default_targets: [],
          default_end: true,
        },
      },
      channels: [],
      output_mapping: { result: "results.echo_1.result" },
      max_steps: 5,
      inline_value_threshold_bytes: 32768,
      layout: { positions: { echo_1: { x: 180, y: 160 } }, viewport: {} },
    };
    await jsonEditor.fill(JSON.stringify(graphPayload, null, 2));
    await page.getByTestId("studio-mode-design").click();
    await page.getByTestId("callstep-node-echo_1").waitFor();
    await page.getByTestId("route-edge-label-echo_1-echo_1").waitFor();
    await page.getByTestId("route-edge-label-echo_1-echo_1").click();
    await page.getByLabel(/Bounded-Loop Visit Guard/).waitFor();

    // Publish @r1
    await page.getByTestId("publish-program-btn").click();
    await page.getByTestId("drift-badge").waitFor();
    assert.match(await page.getByTestId("drift-badge").innerText(), /@r1 · In sync/);

    // Trigger resource version drift -> observe Drift badge -> 1-click Republish @r2
    const resPut = await fetch(`${BASE_URL}/api/resources/${firstOptionVal}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: "Primary Endpoint",
        config: { url: "https://api-v2.example.test", api_key: "[redacted]" },
        expected_version: 1,
      }),
    });
    assert.equal(resPut.status, 200);
    await page.reload({ waitUntil: "networkidle" });
    await page.getByTestId("republish-drift-btn").waitFor();
    await page.getByTestId("republish-drift-btn").click();
    await page.getByTestId("drift-badge").waitFor();
    assert.match(await page.getByTestId("drift-badge").innerText(), /@r2 · In sync/);
    console.log("  [PASS] Journey 3: lumora.graph@1 CallStep + RuleRoute loop + JSON sync + Publish + Drift/Republish");

    // 4. REAL Live Waiting Mediated Approval Journey (wait=false, zero fake seeding!)
    await page.getByTestId("open-run-btn").click();
    await page.getByTestId("confirm-run-btn").click();
    await page.getByTestId("live-budget-hud").waitFor({ timeout: 8000 });
    await page.getByTestId("live-pinned-revision-badge").waitFor();
    assert.match(await page.getByTestId("live-pinned-revision-badge").innerText(), /Pinned @r2/);

    // While operation is paused awaiting approval, verify HOLD badge + real DELTA event frame!
    await page.getByTestId("budget-hold-badge").waitFor({ timeout: 8000 });
    await page.getByTestId("occurrence-badge-echo_1").waitFor();
    assert.match(await page.getByTestId("occurrence-badge-echo_1").innerText(), /echo_1#1/);
    const midHud = await page.getByTestId("live-budget-hud").innerText();
    assert.match(midHud, /HOLD \$0\.0010/);
    assert.match(midHud, /FAIL_FAST/i);
    assert.match(midHud, /cursor #[1-9]\d*/);
    await page.getByTestId("live-stream-strip").locator("button").first().click();
    await page.getByText("op.delta").waitFor({ timeout: 8000 });

    // Click the waiting step node -> approve inline -> operation resumes live & completes!
    await page.getByTestId("callstep-node-echo_1").click();
    await page.getByTestId("inspector-approvals").waitFor({ timeout: 8000 });
    await page.locator('[data-testid^="inspector-approve-"]').first().click();
    await page.getByText(/Decided: APPROVED/).waitFor({ timeout: 8000 });
    await page.getByText("op.completed").waitFor({ timeout: 8000 });
    await page.waitForFunction(
      () => {
        const el = document.querySelector('[data-testid="live-budget-hud"]');
        return Boolean(el && el.textContent && el.textContent.includes("$0.0015"));
      },
      { timeout: 8000 },
    );
    console.log("  [PASS] Journey 4a: Real waiting mediated op resumed live by approval + DELTA/DURABLE stream + $0.0015 spend");

    // 4b. Historical Pinned Revision Isolation: edit draft -> Live Run still renders @r2, NOT draft!
    await page.getByTestId("studio-mode-design").click();
    await page.getByTestId("add-step-btn").click();
    await page.getByTestId("pick-callable-e2e.echo@1").click();
    await page.getByTestId("callstep-node-echo_2").waitFor();
    await page.getByTestId("save-program-btn").click();
    await page.getByText("Draft saved").waitFor({ timeout: 5000 });
    await page.getByTestId("studio-mode-live").click();
    await page.getByTestId("live-pinned-revision-badge").waitFor();
    assert.match(await page.getByTestId("live-pinned-revision-badge").innerText(), /Pinned @r2/);
    await page.getByTestId("callstep-node-echo_1").waitFor();
    assert.equal(await page.getByTestId("callstep-node-echo_2").count(), 0);
    console.log("  [PASS] Journey 4b: Historical @r2 Live Run renders pinned revision graph, isolated from edited draft");

    // 5. Action Inbox: Exact-subject Human Review approval (schema-driven form)
    await page.getByTestId("rail-inbox").click();
    await page.getByTestId("inbox-review-release-diff-review").waitFor();
    await page.getByTestId("approve-review-release-diff-review").click();
    await page.getByText("No pending Human Reviews.").waitFor({ timeout: 5000 });
    console.log("  [PASS] Journey 5: Action Inbox exact-subject Human Review approval");

    // 6. Triggers: Create cron Subscription pinned to @r2 + Test Dispatch -> owner observes svc:* run!
    await page.getByTestId("rail-triggers").click();
    await page.getByLabel("Name", { exact: true }).fill("Nightly Studio Trigger");
    await page.getByTestId("create-subscription-btn").click();
    await page.getByTestId("subscription-row-Nightly Studio Trigger").waitFor();
    await page.getByTestId("dispatch-sub-Nightly Studio Trigger").click();
    await page.getByTestId("live-pinned-revision-badge").waitFor({ timeout: 8000 });
    const subBadge = await page.getByTestId("live-pinned-revision-badge").innerText();
    assert.match(subBadge, /Pinned @r2/);
    assert.match(subBadge, /svc:alice:/);
    await page.getByTestId("live-budget-hud").waitFor();
    await page.getByTestId("callstep-node-echo_1").waitFor();
    console.log("  [PASS] Journey 6: Subscription Trigger Test Dispatch observed by owner with Pinned @r2 & svc:* principal");

    // 7. Cmd+K Command Palette
    await page.getByTestId("rail-cmdk").click();
    await page.getByRole("dialog", { name: "Command Palette" }).waitFor();
    await page.keyboard.press("Escape");

    // 8. Program Environments, per-step Target Environment & two-way JSON Draft sync (M8)
    await page.getByTestId("rail-studio").click();
    await page.getByTestId("studio-mode-design").click();
    await page.getByTestId("environments-panel-btn").click();
    await page.getByTestId("program-environments-panel").waitFor();
    await page.getByTestId("env-name-input").fill("sandbox_ws");
    await page.getByTestId("env-profile-select").selectOption("k8s-sandbox");
    await page.getByTestId("add-env-btn").click();
    await page.getByTestId("declared-env-sandbox_ws").waitFor();

    await page.getByTestId("callstep-node-echo_1").click();
    await page.getByTestId("step-env-select-echo_1").selectOption("sandbox_ws");
    await page.getByTestId("step-env-badge-echo_1").waitFor();

    await page.getByTestId("studio-mode-json").click();
    const envJson = await page.getByTestId("json-draft-editor").inputValue();
    assert.ok(envJson.includes('"sandbox_ws"'), "JSON Draft must include declared environment");
    assert.ok(envJson.includes('"k8s-sandbox"'), "JSON Draft must include selected profile");
    assert.ok(envJson.includes('"environment": "sandbox_ws"'), "JSON Draft must include step environment");

    await page.getByTestId("studio-mode-design").click();
    await page.getByTestId("publish-program-btn").click();
    await page.getByText("Published @r3").waitFor({ timeout: 5000 });
    console.log("  [PASS] Journey 8: Program Environments, per-step target selector, JSON sync & Publish @r3");

    assert.deepEqual(pageErrors, [], `Unexpected page errors: ${pageErrors.join("; ")}`);
    console.log("ALL 8 LIVE HEADLESS CHROME E2E JOURNEYS PASSED (0 page errors).");
  } finally {
    if (browser) await browser.close();
    server.kill("SIGTERM");
    if (serverLogs.trim()) {
      console.error("[server stderr]", serverLogs);
    }
  }
}

runE2E().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
