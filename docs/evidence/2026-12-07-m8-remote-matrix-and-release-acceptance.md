# 2026-12-07: M8 Remote Matrix & Release Acceptance (`C9 + C10`)

Milestone **M8** closes Lumora **v4-Final** release acceptance on `main` (`M0 -> M8` complete):
named environments and operator execution profiles wired end-to-end across Control Plane,
`RunEngineProgramLauncher`, Temporal `CoordinationWorker`, and Developer Cockpit Studio UI;
rebuilt source-matched Control Plane, Temporal worker, UI, and Zero-Vault K8s/OpenShell images;
aligned Helm charts with dedicated receiver ServiceAccount and UI secret isolation; live 8-cell
remote execution matrix + separate API/worker public HTTP launch on Kubernetes + RE-09 Zero-Vault
isolation + immutable artifact retention across adverse cleanup; full-repo dead-code audit and
legacy doc/skill pruning; and clause-by-clause audit of frozen `ADR-0001..0003`.

---

## 1. Exact Source & Container Image Identity

- **Lumora base commit:** `e87e5650` (`feat(v4): complete M7 1:1 product UI cutover`) + M8 unification working tree (uncommitted per release-gate discipline).
- **Companion Run Engine commit:** `35d00a4a9b875a4cd63cc362eec9567035bad268` (`feat(runtime): add attempt activity IDs and worker-side profile resolution`, clean checkout).
- **Ratchet & DSM Lock:** `platform/tests/architecture/v4_ratchet_baseline.json == {}` (`0` legacy references), `LEGACY_DSM_ALLOWLIST == frozenset()` (`0`).

| Image Tag | Image ID (`sha256`) | Size | Source Match (`verify_images.py`) | Zero-Vault Verified |
| --- | --- | --- | --- | --- |
| `lumora-platform:v4-m8` | `sha256:ab9a7d07230e86a0f9cf4b8ef800f1ffe23c201beff8c45b41554cc02acbc45b` | 94.4 MB | 100% Python files exact SHA-256 (619 files); retired paths absent | N/A (Control Plane & Worker) |
| `lumora-receiver:v4-m8` | `sha256:ab17e0d481198789dcb08632cbbeaa0fc76f4b97279971298cc6f7ae171b0fc0` | 109.8 MB | 100% Python files exact SHA-256 (660 files); retired paths absent | **YES** (`pymongo`/`redis` absent; zero vault env vars) |
| `lumora-sandbox:v4-m8` | `sha256:4ae65a14132a5f3e4c6bd51b2b28b7354e1b1d893324796a0cada78009414041` | 1.15 GB | 100% Python files exact SHA-256 (660 files); retired paths absent | **YES** (`pymongo`/`redis` absent; zero vault env vars) |
| `lumora-ui:v4-m8` | `sha256:3bdccc6dda6f1565e444334c010d3b03da198933c0a2bc09c84c1ef86106b91e` | 53.2 MB | Multi-stage Vite production build from pruned `ui/pnpm-lock.yaml` | Nginx `location ^~ /internal/` returns `403` on `/internal/*` and `/internal/*.js`; `200` on `/` & `/config.json` |

---

## 2. Real vs. Simulated Scope & Unverified Gaps

| Surface | Mode in M8 Evidence | Details |
| --- | --- | --- |
| MongoDB (`27018` dedicated / `27017` local) | **Real** | `MongoResourceStore`, `MongoProgramStore`, `MongoAdmissionStore`, `MongoBudgetLedger`, `MongoConnectionStore`, `MongoSubscriptionStore`, `MongoAttemptStateStore`, `MongoAttemptDispatchStore`, `MongoOccurrenceStore`, `MongoArtifactWorkflowRepository`, `MongoVerificationRepository`, `MongoSettingsRepository`, `MongoConsents` |
| Redis (`6380` dedicated / `6379` local) | **Real** | `RedisSingleFlightLock`, session cookies, artifact transfer credential isolation |
| Temporal (`7234` dedicated / local `WorkflowEnvironment`) | **Real** | Live separate-process `lumora-platform worker` (`CoordinationWorker` + `SqliteEnvironmentStore` + shared `MongoAttemptDispatchStore` + `MongoOccurrenceStore`) + `temporalio.worker.Replayer` across parent & child workflows |
| Kubernetes (`kind-lumora-e2e`, v1.36.1) | **Real** | Dedicated `kind` cluster with isolated kubeconfig; real Jobs/Pods running `lumora-receiver:v4-m8` (including budgeted 2-step shared-env `artifacts.store@1` -> `verification.run_check@1` launched via public Control Plane HTTP + separate worker process with cross-process occurrence persistence), non-root, no hostPath/hostNetwork/hostPID/hostIPC, `automountServiceAccountToken=False`, RE-09 `OwnerRef` 0400 Secret envelope, physical deletion verified |
| OpenShell Gateway (`localhost:8090`, mTLS) | **Real** | Dedicated `lumora-e2e-gateway-1` with fresh ECDSA/Ed25519 PKI; real managed sandboxes running `lumora-sandbox:v4-m8`, typed `OpenShellPolicy` allowing only `host.openshell.internal:<port>`, framed stdin RE-09 envelope, physical sandbox/workspace deletion verified |
| Control Plane HTTP, Artifacts & Studio UI | **Real** | Live FastAPI/Uvicorn (`lumora-platform:v4-m8`), live `FileArtifactRepository` + `POST /api/artifacts` / `GET /api/artifacts/{id}/content` byte-for-byte deliverable verification after adverse remote cleanup, live Nginx (`lumora-ui:v4-m8`), real FastMCP HTTP service (`test_action_http.py`), and 8 live headless Chrome Studio journeys |
| External OAuth / Upstream Jira & Paid LLMs | **Simulated / Opt-in** | `FakeOAuthTokenClient` + `httpx.MockTransport` on Control Plane verify `EgressAuthProxy` Bearer injection without paid/external network calls; paid LLM/coding runs remain strictly opt-in (`--live-coding`) |

### Unverified Gaps (Explicitly Recorded)

1. **Strict Landlock filesystem enforcement (`--strict-sandbox-filesystem`):** macOS Docker Desktop kernel lacks `CONFIG_SECURITY_LANDLOCK`; OpenShell ran with `LandlockCompatibility.BEST_EFFORT`. Hard Landlock enforcement requires a Landlock-capable Linux host.
2. **Paid external LLM/coding provider calls:** Intentionally excluded from automated release runs to avoid unplanned spend; exercised via opt-in `--live-coding` with bounded budgets.
3. **Production multi-replica Helm cluster deployment:** All 29 Helm values/Chart YAML files, the dedicated `lumora-receiver` ServiceAccount (`namespace: lumora-sandboxes`, `automountServiceAccountToken: false`), cross-namespace `LUMORA_ATTEMPT_GATEWAY_URL`, mounted worker PVC `LUMORA_ENVIRONMENT_STORE_PATH`, UI secret removal, and `*.yaml.gotmpl` chart references were validated offline, but were not rolled out to an external OpenShift/EKS cluster.

*(Previously recorded Gap #4 — Run Engine `OwnedEnvironment.target` / `ResolvedEnvironment.target` `ExecutorConfig` in Temporal history — is now **CLOSED** via companion Run Engine commit `35d00a4a` (`RE-09b` + `RE-11` `ProfileTarget` / `ProfileResolver`) and verified live in both parent and child Temporal histories.)*

---

## 3. Executed Verification Commands & Results

| Gate / Suite | Command | Result |
| --- | --- | --- |
| Mechanical Gate (`ruff` + 27 AST/DSM/Hexagonal/Anti-Slop invariants) | `./scripts/v4_gate.sh` | **PASS** (27/27) |
| Live Remote Matrix, Named Environments, RE-09/RE-09b/RE-11 Zero-Vault, Child-Owned Env, Named-Env Claim-Check Spill, B-04 Cancel Hold & Separate-Process Public Launch (`kind-lumora-e2e` + OpenShell + Temporal `7234` + Mongo `27018` + Redis `6380`) | `.venv/bin/pytest -v platform/tests/integration/executions/test_remote_matrix_k8s_openshell.py platform/tests/integration/executions/test_public_launch_separate_worker_e2e.py` | **PASS** (4/4 in 129.56s; all 8 matrix cells via RE-11 `ProfileResolver`, K8s+OpenShell shared & child-owned envs + child `environment_imports` + borrower non-deletion + `Replayer`, RE-09 live `AttemptGateway` + `EgressAuthProxy` + taint redaction + real `POST /api/artifacts` / `GET /api/artifacts/{id}/content` byte-for-byte retention after adverse cleanup, and budgeted public HTTP launch via separate `lumora-platform worker` process onto retained K8s Pods proving **zero `ExecutorConfig` fields** in parent/child Temporal histories, **zero throwaway child workflows** per named-env step, **named-environment Claim-Check spill via `/internal/attempt-gateway/blobs/put`** directly from the Zero-Vault K8s receiver before returning to Temporal, and **B-04 `HELD_OUTCOME_UNKNOWN`** on live Temporal workflow cancel) |
| Full Python Suite (SDK, Catalog, Resources, Operations, Programs, ADLC, Connections, Budgets, Admissions, Subscriptions, Policy, Executions, Domain, Application, Adapters, Mongo, Redis, HTTP, MCP) | `.venv/bin/pytest platform/tests --ignore=platform/tests/integration/executions/test_remote_matrix_k8s_openshell.py --ignore=platform/tests/integration/executions/test_public_launch_separate_worker_e2e.py -q` | **PASS** (513/513, 0 skipped, 0 xfail; **517/517** combined with live remote E2E) |
| Container Source-Match & Zero-Vault Audit | `verify_images.py --platform` & `verify_images.py` + `lumora-platform:v4-m8` & `lumora-ui:v4-m8` live container smoke checks | **PASS** (4/4 images; UI `/internal/attempt-gateway/secret.js` -> `403`) |
| Helm Chart YAML, ServiceAccount & UI Isolation Validation | Python YAML + template check across `infra/helm/` | **PASS** (29 YAML files + `lumora-receiver` SA + zero UI `secretRef`) |
| Studio UI Typecheck, 6-Layer DSM Arch, Unit, Contracts, Build & 8-Journey Live Chrome E2E | `cd ui && pnpm typecheck && pnpm test:arch && pnpm test:unit && pnpm test:contracts && pnpm build && pnpm test:e2e` | **PASS** (5/5 arch, 12/12 unit, 14/14 contracts, 8/8 Chrome journeys, 0 page errors) |

---

## 4. Dead-Code Audit, Pass 1 & Pass 2 Review Remediation & Legacy Pruning (`C10`)

- **UI dependencies (`ui/package.json` & `ui/pnpm-lock.yaml`):** Pruned 12 unused npm packages (`@radix-ui/react-{dialog,popover,scroll-area,select,separator,slot,switch,tabs,tooltip}`, `class-variance-authority`, `clsx`, `tailwind-merge`).
- **Python dead modules & docs/skills:** Removed 11 unimported legacy v3 production modules, 11 obsolete v3 test-support/HTTP files, 43 orphaned `.pyc` files, and 16 retired legacy v3 `.cursor/skills/` directories; replaced legacy v3 `docs/program-platform-development.md` with v4-Final guide; updated `README.md`, `ui/README.md`, `integrations/README.md`.
- **Pass 1 & Pass 2 Adversarial Review Root-Cause Remediation:**
  - *Pass 1 (12 findings):* Unified admitted Local & Temporal runs onto `RunEngineProgramRuntime` with `RE-09b` `(workflow_id, env_id, activity_id)` step-lease fencing, versioned `record_minted_token` CAS, and `RE-11` `LumoraProfileResolver` (zero `ExecutorConfig` in Temporal history); enabled child-owned environments; added durable `MongoBlobStore` + worker-side Claim-Check spilling + `project_blob_activity`; split slim `compose_worker` + `BoundWorkerExecutor`; separated `admission_id` / `root_execution_id` / child `execution_id`; enforced per-attempt `ensure_step_approval`/`poll_step_approval` non-reuse; propagated typed `BudgetExceededError` (via `FailureDescriptor.details`) and child `budget_cap_microusd` scopes; unified B-04 `classify_settlement_phase` + lingering-lease cleanup on Temporal cancel; and disabled stale keep-alive reuse on `GatewayHttpClient`.
  - *Pass 2 (14 findings):* Enforced fail-closed `SANDBOXED` placement & `egress_proxy_required=True` when default profile is sandboxed or concrete target is `k8s`/`openshell`; scoped approval listing & resolution (including explicit `token_id`) by `(admission_id, tenant_id, principal_id)`; bound all Claim-Check blob reads/writes/projections to verified `root_execution_id` with bounded recursive nested hydration, projection, and graph `input.*` lookup; derived launcher selection from full transitive closure and enforced remote-connection policy against actual remote targets; persisted `inline_environments` on `PinnedProgramBinding` with unified outermost-to-innermost scope resolution across publish, admit, and mint; fixed nested B-02 caps to attach to immediate parent (`base_scopes[0]`); unified cost+token reserve estimates (`compute_default_budget_estimates`) and added `InMemoryWorkBudgets` + `WorkKind.CHILD`/depth enforcement before durable child start; reordered `finish_step` (`close_step_token` -> settle -> occurrence -> pop lease) and non-destructive `complete_workflow_cleanup` (propagating recovery errors) with full `begin_step` compensation; removed RE-09b wildcard `env_id=None` claims; added deadline-bounded approval polling retries + `close_step_approval_activity` on cancel/deadline; fixed child registration rollback and `TrackedChildHandle.result()` persistence error isolation; added authenticated `/internal/attempt-gateway/blobs/{put,get}` so Zero-Vault receivers hydrate inputs & spill oversized outputs before crossing Temporal (verified live on K8s); and added `run_named_env_reconcile` executing `@op.reconcile` inside the original retained `EnvironmentTarget` with a separately scoped RE-09b reconcile lease. Gap #4 is fully closed.

---

## 5. Clause-by-Clause Frozen ADR Audit (`ADR-0001..0003`)

### ADR-0001: v4 Program Model & Runtime (`K-01..K-12`)

| Clause | Normative Clause (Verbatim Heading) | Verified Implementation & Evidence | Status |
| --- | --- | --- | --- |
| **K-01** | Pure Open Interfaces (`@port`, `@host_port`, `@contract`) | `platform/src/lumora/sdk/*`; `platform/tests/sdk/test_purity_and_exports.py`, `test_ports_contracts_connectors.py`, `test_boundaries.py` | **VERIFIED** |
| **K-02** | Closed 3 Execution Roles & Pure Connectors | `platform/src/lumora/catalog/*`, `platform/src/plugins/*`; `platform/tests/catalog/test_catalog_and_shapes.py` | **VERIFIED** |
| **K-03** | Single-Attempt DI Lifecycle & `.probe()` | `platform/src/lumora/resources/{builder,library,probe}.py`; `platform/tests/resources/*`, `test_action_http.py` | **VERIFIED** |
| **K-04** | Declarative `ShapeRule`s (Zero Control-Plane Plugin Code) | `platform/src/lumora/catalog/{shapes,adapters}.py`; `platform/tests/catalog/*`, `POST /api/operations/{key}/shape` | **VERIFIED** |
| **K-05** | Unified `ProgramRuntime` & Deterministic `lumora.graph@1` | `platform/src/lumora/programs/{runtime,adapters/run_engine,graph/*}.py`; `test_program_runtime.py`, `test_graph_coordinator.py`, `test_run_engine_and_temporal.py` | **VERIFIED** |
| **K-06** | Graph Durability & Large Payload Guard | `platform/src/lumora/programs/{blobs,graph/state,graph/coordinator}.py`; `test_graph_loops_and_blobs.py`, `test_m4_temporal_matrix.py` | **VERIFIED** |
| **K-07** | `Slot[C]` / `ProgramSlot[C]` & `CallBinding` | `lumora/sdk/{slots,environments}.py`, `lumora/programs/revisions/environments.py`, `lumora/bootstrap/program_launcher.py`; `test_execution_profiles_and_environments.py`, `test_remote_matrix_k8s_openshell.py`, `test_public_launch_separate_worker_e2e.py` | **VERIFIED** |
| **K-08** | 3 Platform Records & Acyclic Extension Hooks | `lumora/resources/store.py`, `lumora/programs/revisions/{manifest,publisher,drift}.py`, `lumora/admissions/*`, `lumora/admissions/subscriptions/*`; `test_revisions_and_drift.py`, `test_admissions_mongo_and_api.py`, `test_subscriptions_mongo_and_api.py` | **VERIFIED** |
| **K-09** | Abstract `OperationContext` | `lumora/sdk/context.py`, `lumora/operations/context.py`, `lumora/executions/gateway/adapters/context.py`; `test_operation_invoker.py`, `test_zero_vault_dispatch_and_sandbox.py` | **VERIFIED** |
| **K-10** | Fail-Closed Effects, Mediation & Run Engine Seam `RE-10` | `lumora/operations/{delivery,mediation,invoker,adapters/run_engine}.py`; `test_delivery_policy.py`, `test_re10_run_engine_and_temporal.py`, `test_execution_profiles_and_environments.py` | **VERIFIED** |
| **K-11** | Generic Ephemeral Out-of-Band Envelope (`RE-09`) | `lumora/executions/gateway/adapters/{dispatch_store,mongo_dispatch_store,run_engine_envelope,dispatcher}.py`, `lumora/bootstrap/receiver.py`; `test_zero_vault_dispatch_and_sandbox.py`, `test_remote_matrix_k8s_openshell.py`, `test_public_launch_separate_worker_e2e.py` | **VERIFIED** |
| **K-12** | 1:1 UI Mental Model & Package Ownership | `ui/client/src/*`, `platform/tests/architecture/test_v4_invariants.py`, `ui/tests/{architecture,domain,ui-contracts,e2e/studio-e2e.mjs}` (8/8 live Chrome journeys, 0 page errors) | **VERIFIED** |

### ADR-0002: Trust, Connections & Zero-Vault (`S-01..S-06`)

| Clause | Normative Clause (Verbatim Heading) | Verified Implementation & Evidence | Status |
| --- | --- | --- | --- |
| **S-01** | Fail-Closed `AdmissionPolicy` & `PolicyPresets` | `lumora/policy/{models,admission_policy,presets}.py`, `lumora/programs/revisions/environments.py`; `test_admission_policy_and_loader.py`, `test_execution_profiles_and_environments.py` | **VERIFIED** |
| **S-02** | Plugin Trust Tiers | `lumora/policy/{loader,adapters/ed25519}.py`, `lumora/bootstrap/receiver.py`; `test_policy_ed25519_and_publish_gate.py`, `test_zero_vault_dispatch_and_sandbox.py` | **VERIFIED** |
| **S-03** | Auth Connectors & `My Connections` | `lumora/connections/{models,service,oauth_apps}.py`, `lumora/api/connections.py`; `test_connections_and_broker.py`, `test_connections_mongo_redis_api.py` | **VERIFIED** |
| **S-04** | OAuth 2.0 3LO `CredentialBroker` (Single-Flight + Rotation Fencing) | `lumora/connections/{broker,adapters/redis_lock,adapters/mongo_store}.py`; `test_connections_and_broker.py`, `test_connections_mongo_redis_api.py` | **VERIFIED** |
| **S-05** | Zero-Vault Receiver & Single `AttemptGateway` | `lumora/bootstrap/{receiver,catalog}.py`, `lumora/executions/gateway/*`, `Dockerfile.receiver`, `verify_images.py`, `nginx.conf.template` (`^~ /internal/ -> 403`); `test_remote_matrix_k8s_openshell.py`, `test_public_launch_separate_worker_e2e.py` | **VERIFIED** |
| **S-06** | Taint Redaction | `lumora/operations/redaction.py`, `lumora/executions/gateway/{service,adapters/dispatcher}.py`, `lumora/bootstrap/receiver.py`; `test_zero_vault_gateway_and_re09.py`, `test_remote_matrix_k8s_openshell.py` | **VERIFIED** |

### ADR-0003: Hierarchical Execution Budgets (`B-01..B-05`)

| Clause | Normative Clause (Verbatim Heading) | Verified Implementation & Evidence | Status |
| --- | --- | --- | --- |
| **B-01** | Orthogonal to `WorkBudget` & Exact Integer Accounting | `lumora/budgets/{models,ledger}.py`, `lumora/executions/domain/budgets.py`; `test_budgets_and_deadlines.py`, `test_work_limits.py` | **VERIFIED** |
| **B-02** | Monotonic Scope Chains | `lumora/budgets/ledger.py`, `lumora/admissions/service.py`; `test_budgets_and_deadlines.py` | **VERIFIED** |
| **B-03** | Atomic 3-Phase Ledger (`Reserve -> Execute/Top-Up -> Settle`) | `lumora/budgets/adapters/mongo_ledger.py`, `lumora/executions/gateway/service.py`; `test_budgets_mongo_races.py`, `test_gateway_security_and_budget.py` | **VERIFIED** |
| **B-04** | Conservative `OUTCOME_UNKNOWN` Holds | `lumora/budgets/ledger.py`, `lumora/api/admissions.py`; `test_budgets_and_deadlines.py`, `test_admissions_mongo_and_api.py` | **VERIFIED** |
| **B-05** | Failure Modes (`FAIL_FAST` vs. `GRACEFUL`) & Authoritative Deadlines | `lumora/budgets/{models,service}.py`, `lumora/executions/gateway/service.py`, `lumora/bootstrap/receiver.py`; `test_budgets_and_deadlines.py`, `test_attempt_gateway_and_tokens.py`, `test_zero_vault_dispatch_and_sandbox.py` | **VERIFIED** |
