# Coordinator Programs (Superseded)

> **Status:** Superseded on 2026-12-01 by [ADR-0001](../adr/0001-v4-program-model-and-runtime.md)
> (v4-Final unified `ProgramRuntime` + `lumora.graph@1`).
> The complete historical v13 specification remains preserved in git at commit `ed23364e`.

## Disposition of Checkpoints C1–C10

- **C1–C7 (Retained as historical baseline evidence):** Catalog, publication
  contracts, reviewer dependencies, result routing, mixed delivery, and ADLC
  review recovery remain proven product behavior at their documented snapshots
  and MUST be ported to v4 conformance tests before **M4** deletes their v3 hosts.
- **C8–C10 (Finish ZERO against Program v13 / native graph lowering):**
  - **C8** resumable overlays & `step.uid#visit` observation -> delivered in **M4** (backend) & **M7** (UI).
  - **C9** matched K8s/OpenShell images & remote lifecycle/cleanup -> delivered in **M8**.
  - **C10** final cleanup & documentation parity -> delivered across **M4–M8** Deletion Gates.

See [docs/plan.md](../../plan.md) and [docs/architecture/adr/README.md](../adr/README.md).
