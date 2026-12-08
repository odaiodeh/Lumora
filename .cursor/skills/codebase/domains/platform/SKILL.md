---
name: platform
description: Develop Lumora v4-Final's hexagonal Control Plane, pure lumora.sdk plugins, Programs, Zero-Vault AttemptGateway, and Run Engine integration.
---

# Lumora Platform (`v4-Final`)

Start with [AGENTS.md](../../../../../AGENTS.md), [status](../../../../../docs/status.md),
[plan](../../../../../docs/plan.md), and the frozen ADRs in
[docs/architecture/adr/README.md](../../../../../docs/architecture/adr/README.md).
See [docs/program-platform-development.md](../../../../../docs/program-platform-development.md)
for implemented v4 contracts and commands.

## Architecture Invariants

- **9x9 Lower-Triangular DSM:** `DP1/DP2 (sdk, catalog) <- DP3 (resources) <- DP4 (operations) <- DP5 (programs) <- DP6 (programs.revisions) <- DP7 (connections || budgets, admissions) <- DP8 (admissions.subscriptions) <- DP9 (policy, executions.gateway)`.
- **Pure SDK (`lumora.sdk`):** Zero imports from `lumora.*`, provider SDKs, or Run Engine.
- **Hexagonal Isolation:** Adapters (`pymongo`, `redis`, `runengine`, `fastapi`, `httpx`, `temporalio`, `kubernetes`) live strictly in `adapters/` or `api/` and import inward.
- **Zero-Vault Receivers (`ADR-0002 S-05`):** Receivers never import `pymongo`/`redis` or hold vault master keys; they authenticate strictly via out-of-band RE-09 `attempt_envelope` + `AttemptGateway`.
- **Zero Legacy / Zero Compatibility:** Keep `v4_ratchet_baseline.json == {}` and `LEGACY_DSM_ALLOWLIST == 0`.

## Verification

Run `./scripts/v4_gate.sh` after every edit, and see [run-platform-tests](../../../run-platform-tests/SKILL.md).
