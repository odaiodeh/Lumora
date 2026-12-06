# Request RE-09: Generic Ephemeral Out-of-Band `attempt_envelope` Delivery

- **Status:** Implemented in `run-engine` `f9dbca150c3dab3e4054ca56a6c242e7dbbf0f99` and consumed by Lumora **M6** (`LumoraAttemptEnvelopeProvider` + Zero-Vault `receiver.py`)
- **Verified Run Engine Baseline:** `f9dbca150c3dab3e4054ca56a6c242e7dbbf0f99`
- **Supersedes:** Removed legacy `run-engine-private-receiver-delivery-request.md` (deleted at M6 Zero-Vault Delete Gate)
- **Normative Authority:** [ADR-0001 (`K-11`)](../docs/architecture/adr/0001-v4-program-model-and-runtime.md) & [ADR-0002 (`S-05`)](../docs/architecture/adr/0002-trust-connections-and-zero-vault.md)

---

## 1. Objective

Enable Zero-Vault isolated receivers (Kubernetes Jobs, retained Kubernetes Pods,
OpenShell sandboxes, and local subprocesses) to receive a short-lived,
attempt-scoped opaque `attempt_envelope: bytes` (carrying Lumora's signed
`AttemptToken`) strictly **out of band**, without any secret material ever
entering:

- `InvocationRequest` arguments or metadata,
- `RUNENGINE_PARAMS` or process environment variables,
- process `argv` or pod container `args`,
- Temporal workflow/activity history or replay journals,
- container logs, results, or diagnostic error text.

Run Engine remains 100% agnostic to Lumora's auth, OAuth, and token semantics:
it treats `attempt_envelope` as opaque bytes produced by a dispatcher-side hook.

---

## 2. Dispatcher Hook & Transport Architecture

```text
  Lumora Control Plane          Run Engine Dispatcher           Isolated Receiver
  ────────────────────          ─────────────────────           ─────────────────
           │                              │                             │
           │  register AttemptEnvelopeProvider(ctx) -> bytes            │
           │  (configured ONLY on dispatcher, NEVER in portable req)    │
           │                              │                             │
  ═══════════════════════  PER-ATTEMPT DISPATCH  ════════════════════════
           │                              │                             │
           │◀── build_envelope(verified_origin) ──                      │
           │    (engine-verified run_id,  │                             │
           │     generation, attempt,     │                             │
           │     env_id, deadline)        │                             │
           │                              │                             │
           │──▶ opaque bytes (AttemptToken) ──▶                         │
           │                              │                             │
           │                              │  Deliver out-of-band:       │
           │                              │  • K8s Job: 0400 Secret     │
           │                              │  • Process / OpenShell /    │
           │                              │    retained exec: framed    │
           │                              │    private stdin prelude    │
           │                              ├────────────────────────────▶│
           │                              │                             │
           │◀═════════ HTTPS /internal/attempt-gateway/* ═══════════════┤
           │           (authenticated by AttemptToken ONLY)             │
           ▼                              ▼                             ▼
```

---

## 3. Transport Specifications

### 3.1 Kubernetes Invocation-Owned Jobs (Race-Free Suspended-Job Sequence)

To guarantee zero orphaned Secrets on dispatcher crash AND zero race window
before Pod start:

```text
  Dispatcher (Run Engine)              Kubernetes API              Job Pod
  ───────────────────────              ──────────────              ───────
            │                                 │                       │
            │ 1. Create V1Job(suspend=True)   │                       │
            │    volume: secret(0400, RO)     │                       │
            ├────────────────────────────────▶│ returns job.metadata  │
            │                                 │         .uid          │
            │                                 │                       │
            │ 2. Create V1Secret(data=env)    │                       │
            │    OwnerReference:              │                       │
            │      uid = job.metadata.uid     │                       │
            │      controller = True          │                       │
            ├────────────────────────────────▶│ GC-bound to Job       │
            │                                 │                       │
            │ 3. Patch V1Job(suspend=False)   │                       │
            ├────────────────────────────────▶│ schedules Pod         │
            │                                 ├──────────────────────▶│
            │                                 │ reads /run/envelope   │
            │                                 │ (mode 0400, tmpfs)    │
            ▼                                 ▼                       ▼
```

- **Crash / Orphan Safety:**
  - If the dispatcher crashes after Step 1 (before Step 2 or 3), Kubernetes
    never schedules the Pod; an engine orphan-reconciliation sweep deletes
    abandoned `suspend=True` Jobs older than a bounded grace window.
  - When the Job finishes, is cancelled, or is deleted, Kubernetes garbage
    collection automatically deletes the owned Secret.
  - The Secret volume is mounted read-only with mode `0400`; envelope bytes
    MUST NOT appear in `V1Job` env vars, annotations, or container args.

### 3.2 Process, OpenShell, and Retained-Pod `exec`

- Deliver `attempt_envelope` over a **framed private stdin prelude** (length-prefixed
  binary/JSON header consumed before workload payload begins) on the spawned
  process / `exec` stream.
- Never write the envelope to world-readable paths, shared environment files,
  shell command strings, or persistent retained-environment filesystem state
  (so subsequent attempts in a retained/borrowed environment cannot read prior
  attempts' tokens).

---

## 4. Security & Reliability Invariants

1. **Engine-Verified Origin:** The dispatcher hook receives engine-verified
   `namespace`, `workflow_id`, `run_id`, `generation`, `attempt`, `env_id`, and
   `deadline`. Application metadata in `InvocationRequest` is untrusted.
2. **Fresh Envelope Per Attempt:** Retries (`attempt=2`) MUST invoke the hook
   again; stale envelopes MUST NEVER be reused across attempts.
3. **Failure Isolation:** If envelope cleanup fails *after* the invocation has
   succeeded, the engine MUST NOT re-execute the succeeded invocation solely to
   retry cleanup; emit a cleanup diagnostic and rely on GC / orphan sweep.
4. **Canary Verification:** Acceptance tests inject a unique canary string into
   `attempt_envelope` and assert its absence from Temporal history, dispatcher
   logs, `kubectl get pod -o yaml`, stdout/stderr logs, and error payloads across
   Thread, Process, K8s (owned + retained/borrowed), and OpenShell.
