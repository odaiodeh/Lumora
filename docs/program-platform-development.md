# Lumora v4-Final Development & Operations Guide

> Binding architectural rules live in [AGENTS.md](../AGENTS.md) and the frozen ADRs:
> [ADR-0001](architecture/adr/0001-v4-program-model-and-runtime.md),
> [ADR-0002](architecture/adr/0002-trust-connections-and-zero-vault.md), and
> [ADR-0003](architecture/adr/0003-hierarchical-execution-budgets.md).

## 1. Architecture & 9x9 Lower-Triangular DSM

Lumora v4-Final enforces a strict lower-triangular dependency matrix (`platform/tests/architecture/test_boundaries.py` and `test_v4_invariants.py`) with zero upward imports, zero peer coupling between `connections` and `budgets`, and `v4_ratchet_baseline.json == {}`:

| Rank | Package(s) | Ownership |
| --- | --- | --- |
| DP1 | `lumora.sdk` | Pure declarations (`@port`, `@host_port`, `@contract`, `@resource_type`, `@operation_type`, `@coordinator_type`, `Ref[P]`, `Slot[C]`, `ProgramSlot[C]`, `NamedEnvironmentSpec`, `Effects`, `Mediation`). Zero `lumora.*` or engine imports. |
| DP2 | `lumora.catalog` | Unified Tier-1/Tier-2 manifest registry, K-02 role separation, declarative `ShapeRuleEngine`, `ContractAdapterEngine`. |
| DP3 | `lumora.resources` | UUID `Ref[P]`, single-attempt `AsyncExitStack` `ResourceDagBuilder`, `ResourceLibraryService`, `FernetSecretCipher`, live `.probe()`, `MongoResourceStore`, DNS-pinned `HttpxClientPool`, `SubprocessSshTransport`. |
| DP4 | `lumora.operations` | `OperationInvoker`, RE-10 safe delivery (`DispatchPhase`, `max_attempts=1`), `MediationGate`, `TaintRedactor`, `ToolSelectionResolver`, local subprocess & workspace host ports. |
| DP5 | `lumora.programs` | Unified `ProgramRuntime` (`LocalProgramRuntime` & `RunEngineProgramRuntime`), built-in `lumora.graph@1` (`CallStep`, `MatchRoute`, `RuleRoute`, `max_steps`), `lumora.{map,repeat,choose,wait}@1`, `MongoProgramStore`, C8 occurrences. |
| DP6 | `lumora.programs.revisions` | Immutable non-secret `RevisionManifest` lockfiles, SHA-256 digests, drift/republish, explicit child adoption, named environment validation, Tier-2 publishing. |
| DP7 | `lumora.connections` \|\| `lumora.budgets` -> `lumora.admissions` | Uncoupled OAuth 2.0 3LO `CredentialBroker` (Redis single-flight + CAS fencing) and exact micro-USD `BudgetLedger` (3-phase Reserve/Top-Up/Settle, `OUTCOME_UNKNOWN` holds, workflow-time deadlines), united behind `AdmitExecution` & `AdmissionRecord`. |
| DP8 | `lumora.admissions.subscriptions` | `cron`, `webhook` (HMAC-SHA256 `event_id` + body), and `stream` (ack-after-admit) triggers pinned to `ProgramRef@rev` under `svc:*` `ServicePrincipal`. |
| DP9 | `lumora.policy`, `lumora.executions.gateway` | Fail-closed `AdmissionPolicy`, Ed25519 zero-import Tier-2 loader, single `AttemptGateway`, HMAC `AttemptToken`, durable `MongoAttemptStateStore`, gap-free `ControlEnvelope` downlink, `EgressAuthProxy`, RE-09 `LumoraAttemptEnvelopeProvider`, `ZeroVaultExecutionDispatcher`. |

## 2. Execution Profiles & Named Environments

Operators configure execution profiles in `PlatformSettings.execution_profiles` (plus optional YAML `execution_policy_files` and `ProfileAccessPolicy`), exposed non-secretly through `GET /api/execution-profiles`.

- **Program Environments:** Programs declare `environments: dict[str, OwnedEnvironmentSpec | ImportedEnvironmentSpec]`.
- **Per-Step Placement:** `OperationBinding.environment` routes steps to `EnvironmentTarget(name=...)` via Run Engine `RunRequest.environments`. Fail-closed `SANDBOXED` enforcement applies to `Mediation.NONE` and Tier-2 operations at Publish, Admission, and `AttemptToken` minting.
- **Child Sharing:** `ProgramBinding.environment_imports` forwards borrowed environments to child Programs with borrower non-deletion (parent retains its environment across child success or failure) and physical cleanup on terminal/adverse completion.

## 3. Control Plane, Temporal Worker & Zero-Vault Receivers

### CLI Entrypoints (`lumora-platform`)

```sh
# Control Plane HTTP API (exposes GET /api/health and all /api/* + /internal/attempt-gateway/*)
LUMORA_STORAGE=mongo LUMORA_MONGO_URI=mongodb://127.0.0.1:27017 \
LUMORA_CREDENTIAL_ENCRYPTION_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
LUMORA_AUTHENTICATION=development LUMORA_DEVELOPMENT_USER=alice \
lumora-platform serve --host 0.0.0.0 --port 8003

# Temporal Coordination Worker wired to AttemptGateway RE-09 envelopes (default queue: lumora-programs-v4)
LUMORA_HOST='{"runner_type":"temporal","endpoint":"127.0.0.1:7233","namespace":"default","task_queue":"lumora-programs-v4"}' \
LUMORA_ATTEMPT_GATEWAY_URL=http://lumora-platform-be:8003 \
lumora-platform worker
```

### Zero-Vault Receiver Images (`ADR-0002 S-05`)

Built from `platform/tests/infra/Dockerfile.receiver` using `"/opt/lumora[receiver,telemetry]"` (zero `pymongo`, zero `redis`, zero vault keys or DB URIs). Receivers authenticate exclusively from the out-of-band RE-09 `attempt_envelope` (K8s `OwnerRef` 0400 Secret or framed stdin prelude) and call Control Plane `AttemptGateway` over `/internal/attempt-gateway/*` (blocked with HTTP `403` on public UI Nginx ingress).

## 4. Verification & Mechanical Gates

```sh
# 1. Mandatory mechanical gate (ruff + 27 AST/DSM/hexagonal/anti-slop checks)
./scripts/v4_gate.sh

# 2. Full Python unit, adapter, integration, Mongo, Redis & ADLC suites
.venv/bin/pytest platform/tests \
  --ignore=platform/tests/integration/executions/test_remote_matrix_k8s_openshell.py

# 3. Dedicated remote matrix (Local/Temporal x Thread/Process/K8s/OpenShell + RE-09 Zero-Vault)
.venv/bin/pytest platform/tests/integration/executions/test_remote_matrix_k8s_openshell.py -v

# 4. Developer Cockpit Studio UI (typecheck, 6-layer DSM arch, unit, contracts, build, 8-journey Chrome E2E)
cd ui && pnpm run typecheck && pnpm run test:arch && pnpm run test:unit && pnpm run test:contracts && pnpm run build && pnpm run test:e2e
```
