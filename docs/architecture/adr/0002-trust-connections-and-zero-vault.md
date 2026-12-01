# ADR-0002: Trust Tiers, My Connections (OAuth 2.0), and Zero-Vault Execution

- **Status:** Accepted (Frozen — Co-Frozen with ADR-0001 & ADR-0003)
- **Date:** 2026-12-01
- **Clauses:** `S-01` .. `S-06`
- **Depends On:** [ADR-0001](0001-v4-program-model-and-runtime.md) (`K-01`, `K-04`, `K-08`, `K-09`, `K-10`, `K-11`)

---

## 1. Context & Problem

In v3, isolated receivers carried infrastructure connections (`mongo_uri`,
`redis_uri`, `credential_encryption_key`) or host-mounted secret directories,
authentication lived in deferred `AuthHandle` closures scattered across
`services/auth`, and third-party plugins had no clean containment boundary from
Control-Plane Python imports.

`ADR-0002` establishes a strict zero-vault execution architecture where
long-lived credentials NEVER leave the Control Plane, OAuth 2.0 3LO tokens
refresh safely under concurrency without retry storms, and untrusted or
unmediated workloads are fail-closed sandboxed.

---

## 2. Architecture Visuals

### 2.1 Zero-Vault Control Plane vs. Isolated Receiver & Single `AttemptGateway`

```text
  ╔════════════════════════════════════════════════════════════════════════╗
  ║                   LUMORA CONTROL PLANE (Trusted Vault)                 ║
  ║                                                                        ║
  ║  ┌───────────────────┐  ┌─────────────────────┐  ┌──────────────────┐  ║
  ║  │ AdmissionPolicy   │  │ My Connections &    │  │ BudgetLedger     │  ║
  ║  │ • PolicyPresets   │  │ CredentialBroker    │  │ (ADR-0003)       │  ║
  ║  │ • Trust-tier gate │  │ • Encrypted refresh │  │ • Micro-USD cap  │  ║
  ║  │ • Mediation check │  │   & client_secret   │  │ • Wall deadline  │  ║
  ║  └─────────┬─────────┘  └──────────┬──────────┘  └────────┬─────────┘  ║
  ║            └───────────────────────┼──────────────────────┘            ║
  ║                                    ▼                                   ║
  ║  ┌──────────────────────────────────────────────────────────────────┐  ║
  ║  │  AttemptGateway  (/internal/attempt-gateway/*)                   │  ║
  ║  │  • Validates signed, short-lived AttemptToken (attempt-bound)    │  ║
  ║  │  • Serves: static secrets, JIT OAuth access_token, workflow      │  ║
  ║  │    creds, DELTA/LATEST/DURABLE streams, HITL approvals, top-ups  │  ║
  ║  │  • Taint Redactor scrubs redeemed secret values from all egress  │  ║
  ║  └───────────────▲────────────────────────────────────┬─────────────┘  ║
  ╚══════════════════╪════════════════════════════════════╪════════════════╝
                     │ HTTPS + AttemptToken               │ RE-09 Out-of-Band
                     │ (ONLY network control channel)     │ attempt_envelope
                     │                                    ▼
  ┌──────────────────┴─────────────────────────────────────────────────────┐
  │                 ISOLATED ZERO-VAULT RECEIVER (K8s / OpenShell)         │
  │                                                                        │
  │  • Carries ZERO mongo_uri, ZERO redis_uri, ZERO vault master key       │
  │  • Receives ONE attempt-scoped AttemptToken via RE-09 (never env/argv) │
  │  • Optional Egress Auth Proxy injects Bearer header on the wire so     │
  │    untrusted code never reads raw OAuth tokens                         │
  └────────────────────────────────────────────────────────────────────────┘
```

### 2.2 Plugin Trust Tiers & Fail-Closed Mediation Containment

```text
  PLUGIN INSTALL                 CONTROL PLANE              EXECUTION RECEIVER
  ──────────────                 ─────────────              ──────────────────
  Tier-1: TRUSTED_CODE     ──▶   Python loaded in catalog   Trusted OR Sandboxed
  (operator-installed)           • ShapeRule data only      (per Mediation & Policy)

  Tier-2: UNTRUSTED_SANDBOX ──▶  Signed JSON manifest ONLY  FORCED SANDBOXED
  (user / external plugin)       • ZERO Python imported     • Zero-vault receiver
                                   in Control Plane         • Zero privileged host ports

  MEDIATION CONTAINMENT (applies to ALL tiers, including agents.deep@1 & codex)
  ──────────────────────────────────────────────────────────────────────────────
  • Mediation.FULL  ──▶ Platform mediates tool calls & approvals (may run trusted)
  • Mediation.NONE  ──▶ Unmediated inner loop/shell ──▶ FORCED SANDBOXED +
                        ZERO privileged host ports (checked at Publish & Admit)
```

### 2.3 OAuth 2.0 3LO Single-Flight Refresh & Rotation Fencing

```text
  Worker A         Worker B         CredentialBroker (CP)          IdP
  ────────         ────────         ─────────────────────          ───
     │                │                      │                      │
     │ mint(conn_1)   │                      │                      │
     ├───────────────▶│ mint(conn_1)         │                      │
     │                ├─────────────────────▶│ 1. Acquire per-conn  │
     │                │                      │    lock (lease<IdP)  │
     │                │                      │ 2. Read (gv, rg)     │
     │                │   (waits on lock     │ 3. Persist pending   │
     │                │    single-flight)    │    refresh intent    │
     │                │                      │ 4. POST /token       │
     │                │                      ├─────────────────────▶│
     │                │                      │ ◀── new access +     │
     │                │                      │     rotated refresh ─┤
     │                │                      │ 5. CAS commit on     │
     │                │                      │    (gv, rg -> rg+1)  │
     │ ◀── access ────┼──────────────────────┤                      │
     │                │ ◀── same fresh ──────┤ (0 extra IdP calls)  │
     │                │     access token     │                      │
  ═══════════════════  STALE REFRESHER invalid_grant  ═══════════════════
     │                │                      │                      │
     │                │    stale refresh     │ 1. IdP returns       │
     │                │    returns late ────▶│    invalid_grant     │
     │                │                      │ 2. Fence check on    │
     │                │                      │    (gv, rg):         │
     │                │                      │    • Changed? Reread │
     │                │                      │      (do NOT poison) │
     │                │                      │    • Current? Mark   │
     │                │                      │      NEEDS_REAUTH    │
     ▼                ▼                      ▼                      ▼
```

### 2.4 RE-09 Race-Free Kubernetes Secret Delivery (`attempt_envelope`)

```text
  Dispatcher (Run Engine)              Kubernetes API              Job Pod
  ───────────────────────              ──────────────              ───────
            │                                 │                       │
            │ 1. Create V1Job(suspend=True)   │                       │
            ├────────────────────────────────▶│ returns job.uid       │
            │                                 │                       │
            │ 2. Create Secret(mode=0400)     │                       │
            │    OwnerRef(uid=job.uid,        │                       │
            │             controller=True)    │                       │
            ├────────────────────────────────▶│ Secret bound to Job   │
            │                                 │                       │
            │ 3. Patch V1Job(suspend=False)   │                       │
            ├────────────────────────────────▶│ schedules Pod         │
            │                                 ├──────────────────────▶│
            │                                 │  reads mounted 0400   │
            │                                 │  attempt_envelope     │
            │                                 │                       │
            │ (Orphan GC reaps any suspended  │ (Job deletion GC's    │
            │  Job abandoned on crash)        │  Secret automatically)│
            ▼                                 ▼                       ▼
```

---

## 3. Normative Clauses (`S-01` .. `S-06`)

### `S-01` — Fail-Closed `AdmissionPolicy` & `PolicyPresets`
- `AdmissionPolicy` is evaluated at **both** Publish time and Admission / JIT
  `AttemptToken` minting. Authoritative services MUST re-read persisted
  receipts rather than trusting caller-supplied claims.
- Declarative `Plugin.policy_presets` seed default guardrails, including:
  - `RequireNamespaceIssuer` (restricting privileged issuers/contracts to
    operator-trusted namespaces).
  - `IsolateHostPorts` (denying host-port exposure outside allowed placements).
  - **Mediation Containment:** Any Operation with `mediation=Mediation.NONE`
    (such as `codex` or `agents.deep@1`) MUST run in a `SANDBOXED` placement
    with **zero** privileged host ports.

### `S-02` — Plugin Trust Tiers
- **Tier-1 (`TRUSTED_CODE`):** Operator-installed Python plugins. Even Tier-1
  plugins MUST express dynamic contracts/host-ports via pure `ShapeRule` data
  (`K-04`) and obey `lumora.sdk` import purity (`K-12`).
- **Tier-2 (`UNTRUSTED_SANDBOX`):** Registered via a signed declarative manifest
  ONLY. Zero Python code from a Tier-2 plugin may ever be imported in the
  Control Plane; its Operations execute exclusively on `SANDBOXED` zero-vault
  receivers.

### `S-03` — Auth Connectors & `My Connections`
- Authentication is modeled as an ordinary `@resource_type` providing `@port`
  `HttpAuth` or `BearerAuth`, with explicit `principal_mode = OWNER | CALLER`.
- `AdmitExecution` resolves every required principal once at run start,
  validates required OAuth scopes fail-fast, and pins `(connection_id, grant_version)`
  into `AdmissionRecord.grants` (`K-08`).
- Revoked consent or mismatched `grant_version` fails closed before any
  `AttemptToken` is minted.

### `S-04` — OAuth 2.0 3LO `CredentialBroker` (Single-Flight + Rotation Fencing)
- Encrypted `refresh_token` and `client_secret` remain strictly inside the
  Control-Plane Connection Store (`lumora/connections/`) and NEVER cross into
  workers, Temporal history, logs, or `RevisionManifest`.
- Token refresh MUST enforce:
  1. Per-connection distributed single-flight lock with lease shorter than the
     IdP timeout so `N` concurrent callers trigger at most `1` IdP call.
  2. Monotonic fencing token + CAS `rotation_generation` (`rg`) + pre-IdP
     `pending_refresh` intent persisted before calling the IdP.
  3. Atomic commit of rotated `refresh_token` + incremented `rg` **before**
     returning the new `access_token` to any caller.
  4. **Stale `invalid_grant` fencing:** Both success and `invalid_grant` are
     checked against `(grant_version, rotation_generation)`. A stale refresher
     whose `(gv, rg)` has already advanced MUST re-read current state and NEVER
     poison a newly reauthorized connection. Only a current-generation
     `invalid_grant` transitions the connection to non-retryable `NEEDS_REAUTH`
     (preventing retry storms).
- Optional **Egress Auth Proxy** injects `Bearer` headers on the wire for
  untrusted workers with zero plugin code changes.

### `S-05` — Zero-Vault Receiver & Single `AttemptGateway`
- Isolated receivers (`lumora/bootstrap/receiver.py`) MUST carry **zero**
  `mongo_uri`, `redis_uri`, or vault master encryption keys.
- Before each attempt, the Control Plane mints one signed, short-lived
  `AttemptToken` bound to `(root_execution_id, execution_id, call_key, attempt, grant_version, exp <= deadline)`
  and delivers it exclusively via RE-09 `attempt_envelope` (`K-11`).
- Receivers communicate exclusively with `/internal/attempt-gateway/*` for:
  - Static secret redemption (scoped strictly to the attempt's `Ref[P]` DAG),
  - JIT OAuth `access_token` minting,
  - Scoped workflow credentials,
  - Micro-batched `DELTA` + lossless `LATEST` / `DURABLE` event streams,
  - Resumable HITL tool approvals,
  - Incremental budget top-ups ([ADR-0003](0003-hierarchical-execution-budgets.md)).
- Cross-root, expired, revoked, or replayed `AttemptToken`s fail closed.

### `S-06` — Taint Redaction
- Every secret value redeemed through `AttemptGateway` during an attempt is
  registered in the attempt's taint set and scrubbed from emitted events,
  exception diagnostics, logs, and serialized outputs before persistence or
  return.

---

## 4. Consequences & Hard Deletions

- **Deleted at `M5`–`M6`:** `services/auth` deferred `AuthHandle` closures,
  direct credential lookups in `services/access/admission.py`, non-`AdmitExecution`
  run entrypoints, receiver `mongo_uri`/`redis_uri`/`credential_encryption_key`,
  `MongoConfigurationSecrets`, `RedisApprovalGate`, `RedisInteractionStore`,
  `FileWorkflowCredentials`, and duplicate schedule/event admission paths.
