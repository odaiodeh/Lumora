# Program platform evidence

Start with [status](../status.md) and [plan](../plan.md). Read evidence for specific verification questions; records describe tested snapshots, not live plans or authorization.

## Latest checkpoint

- [2026-12-07: M8 Remote Matrix & Release Acceptance (`C9 + C10`)](2026-12-07-m8-remote-matrix-and-release-acceptance.md): Named environments & `GET /api/execution-profiles` wired into Programs, `RunEngineProgramLauncher`, separate-process `lumora-platform worker` & Studio UI (8/8 live Chrome journeys); rebuilt SHA-256-verified Control Plane, Worker, UI & Zero-Vault K8s/OpenShell images + aligned Helm charts (`lumora-receiver` SA, zero UI `secretRef`, `^~ /internal/`); live 8-cell `{Local,Temporal}x{Thread,Process,K8s,OpenShell}` matrix, shared envs, child `environment_imports`, borrower non-deletion, RE-09 Zero-Vault `AttemptGateway`/`EgressAuthProxy`/taint/real artifact retention across adverse cleanup, separate-worker public K8s launch & Temporal `Replayer` (4/4 live E2E + 495/495 Python tests = 499/499); full-repo dead-code & doc/skill prune; verbatim `ADR-0001..0003` audit (`ratchet == 0`, `DSM allowlist == 0`).
- [2026-12-06: M7 1:1 Product UI Cutover (Developer Cockpit Studio)](2026-12-06-m7-product-ui-cutover.md): Clean-slate 6-layer lower-triangular UI DSM (`@xyflow/react`, Zod v4, configurable-baseUrl `ControlPlaneClient`, 100% v3 UI purge), 3 thin `/api/admissions` UI seams (`list`, `execute`, `approvals`), unified `Design | JSON Draft | Live Run` spatial graph, clickable `MatchRoute`/`RuleRoute` bounded-loop edges, 4-tab Library, Action Inbox, Triggers, `Cmd+K`, automated UI DSM/unit/contract checks, 7-journey live headless Chrome E2E against v4 FastAPI, and Astra 6.2 High review gate.
- [2026-12-06: M6 Ingress, Policy & Zero-Vault](2026-12-06-m6-ingress-policy-zero-vault.md): DP8 Subscriptions (`cron`/`webhook`/`stream`, `svc:*` delegation, HMAC `event_id` binding, `/api/subscriptions`), DP9 `AdmissionPolicy` + Ed25519 Tier-2 zero-import loader, single `AttemptGateway` + durable `MongoAttemptStateStore` + gap-free `ControlEnvelope` downlink + `EgressAuthProxy` + `ZeroVaultExecutionDispatcher`/`ZeroVaultProcessExecutor` over RE-09 framed stdin, Zero-Vault `receiver.py`, Zero-Vault Delete Gate, and 2-pass Astra 6.2 High remediation.
- [2026-12-06: M5 Admission, `My Connections` & `ExecutionBudget`](2026-12-06-m5-admission-connections-budgets.md): `AdmitExecution` + immutable `AdmissionRecord` + `AdmittedExecutionRunner`, `My Connections` OAuth 3LO + Redis single-flight + CAS rotation fencing + Jira 3LO (`OWNER`/`CALLER`), exact micro-USD `BudgetLedger` + monotonic chains + `OUTCOME_UNKNOWN` holds + workflow-time deadlines, real Mongo/Redis/ASGI tests, and 2-pass Astra 6.2 High remediation.
- [2026-12-06: M3–M4 Operations, Programs, `lumora.graph@1` & Lockfiles](2026-12-06-m3-m4-operations-programs.md): RE-10 safe delivery (`run-engine` `f9dbca1`), 10 Operation plugins, unified `ProgramRuntime` (zero `runengine.programs.graph`), built-in `lumora.graph@1`, non-secret `RevisionManifest`, C8 occurrences, shipped ADLC/Git/Review/Verification execution, real Mongo + Temporal parent/child replay, and 2-pass Astra 6.2 High gates.
- [2026-11-14: Graph overlays](2026-11-14-graph-overlays.md) / [Wait](2026-11-14-wait-observation.md) / [Inline controls](2026-11-14-inline-controls.md) / [Nested authoring](2026-11-14-nested-authoring.md) / [Occurrences](2026-11-12-occurrences.md) / [Call sites](2026-11-12-call-sites.md) / [ADLC recovery](2026-11-12-adlc-review-recovery.md) / [Mixed delivery](2026-11-12-mixed-delivery.md) / [Strategies](2026-11-12-coordinator-strategies.md): preserved historical v3 C5–C8 baselines.

- [2026-11-11: Result routing](2026-11-11-result-routing.md) accepts C7 locally/API/client; [reviewer dependencies](2026-11-11-reviewer-dependencies.md): Design 2/Engineering 4 replace direct review calls; application and native composition checks. Builds on [persisted confirmation](2026-11-11-review-confirmation.md); mixed delivery/recovery remains.
- [2026-11-11: Coordinator Step A](2026-11-11-coordinator-step-a.md): unsaved dependency discovery, integrated editor, contract acceptance and scoped verification. Step B is active.
- [2026-11-11: Configured contracts](2026-11-11-configured-contracts.md) and [published interfaces](2026-11-11-published-interfaces.md): frozen refinements, dependency expectations, normalization and drift checks; earlier scoped records.
- [2026-11-11: Resource capture](2026-11-11-configuration-resources.md) and [coordinator foundation](2026-11-11-coordinator-foundation.md): construction parity, catalog, dependency preparation and typed payloads; earlier scoped checkpoints.
- [2026-11-10: Lumora naming](2026-11-10-lumora-rename.md) and [checkout/Git remote](2026-11-10-lumora-checkout.md): canonical identity, package/configuration cutover, preserved worktree and tooling.
- [2026-11-09: Flareward](2026-11-09-checkout-rename.md) / [naming](2026-11-09-flareward-rename.md) / [structure](2026-11-09-repository-structure.md); [2026-11-08: file/Git](2026-11-08-git-completion.md) / [contracts](2026-11-08-completion-contracts.md) / [live authored](2026-11-08-live-feature-authoring.md) / [controlled](2026-11-08-feature-authoring.md) / [generic](2026-11-08-program-authoring.md) / [review](2026-11-07-review-evidence.md).
- [2026-11-07: unified Program model](2026-11-07-unified-program-model.md): generic data state, explicit conversation, one authoring path; 1,047 tests and UI gates pass.
- [2026-11-07: configurable designer](2026-11-07-configurable-designer.md): real planning/coding App, native revision/repair and shared file loading; extends [live UI](2026-11-06-live-feature-ui.md) and [unchanged reuse](2026-11-06-engineering-reuse.md). Full authoring/canvas remain open; review evidence is covered above.
- [2026-11-06: content handoff](2026-11-06-content-handoff.md): real Codex/isolated checks/final review via HTTP; extends [normal OpenShell](2026-11-06-normal-openshell.md), [strict profile](2026-11-05-candidate-profile.md), [checker boundary](2026-11-05-checker-boundary.md), [placement](2026-11-05-checker-placement.md) and [retirement](2026-11-05-check-lifecycle.md).
- [2026-11-05: Python checks](2026-11-05-python-checks.md): bounded credential-free candidate transport and controlled source checks.
- [2026-11-05: Program checks](2026-11-05-program-checks.md): operator-pinned verifier execution, separate authority and durable reports. Also [2026-11-06: Engineering production checks](2026-11-06-engineering-program-checks.md): pinned private verifier, repair and actual App; extends [feature UI](2026-11-05-feature-ui.md). Also [2026-11-05: shared execution](2026-11-05-execution-workbench.md): pinned inputs, owner review queries, shared reviews and browser continuation/cancellation.
- [2026-11-05: configuration UI](2026-11-05-program-configuration.md): nested fields, saved capture, placement and actual browser execution.
- [2026-11-05: coding repair/capture](2026-11-05-coding-repair.md): encrypted resources, preparation and restored CLI repairs.
- [2026-11-05: feature design/composition](2026-11-05-feature-design.md): versioned review, gating and feedback.
- [2026-11-05: coding candidate](2026-11-05-coding-candidate.md): typed coding to durable bytes, native handoff and portable-model fix.
- [2026-11-05: curated inspection](2026-11-05-curated-inspection.md): reconciled admin base/owner probes and native clients.
- [2026-11-05: curated administration](2026-11-05-curated-administration.md): atomic publication, revision fences, clients and old-service retirement.
- [2026-11-05: native reporting](2026-11-05-native-reporting.md): root analytics, clients and statistics retirement.
- [2026-11-05: native startup](2026-11-05-native-startup.md): canonical CLI, service image, Temporal worker proof and Helm wiring.
- [2026-11-05: workload/graph boundaries](2026-11-05-graph-boundaries.md): shared services, explicit node bindings and saved sessions.
- [2026-11-05: managed artifact capabilities](2026-11-05-managed-artifacts.md): root-scoped artifact access, Local Engineering and terminal retirement.
- Earlier Engineering: [artifacts](2026-11-05-engineering-artifacts.md), [native Local](2026-11-05-engineering-native.md), [application](2026-11-05-engineering-slice.md); fixture candidates and deterministic peers, not live coding acceptance.
- [2026-11-05: event credential rotation](2026-11-05-event-rotation.md) / [frozen placement](2026-11-05-frozen-placement.md) / [direct issuance](2026-11-05-direct-issuance.md) / [verification outcome consistency](2026-11-05-verification-outcomes.md) / [auth expiry](2026-11-05-auth-expiry.md) / [source settings](2026-11-05-source-settings.md): earlier v3 access/verification snapshots.
- [2026-11-05: authenticated event admission](2026-11-05-event-admission.md)
  records immutable source consent, frozen template binding, canonical deduplication,
  native review/verification, API/worker recovery/replay/privacy and production clients.
- [2026-11-05: multi-purpose admission recovery](2026-11-05-admission-recovery.md)
  records cancellation/JSON identity corrections, actual Mongo partial/lost-ack
  recovery and concurrent two-purpose Temporal roots across an API-only restart.
- [2026-11-05: managed credential progress](2026-11-05-managed-credentials.md)
  records human-authorized manual/Session admission, recoverable issuance, managed
  delivery/cleanup, bounded scheduled consent and native/client proof at that snapshot.
  Later event/recovery records above extend it; remaining scope is in current status.
- [2026-11-04: persisted workflow grant retirement](2026-11-04-credential-retirement.md)
  records the preceding grant-metadata checkpoint and its limitations.
## Historical lookup

The [historical record](archive/execution-platform-migration-2026-11-04.md) preserves the removed ledger. Search relevant headings with `rg -n '^##?#+ '`; read bounded sections only. Historical queues and compatibility instructions do not override the current goal, status, plan or target.

| Question | Relevant archived section |
| --- | --- |
| Typed graph-independent operations | [Element contracts](archive/execution-platform-migration-2026-11-04.md#graph-independent-element-contracts-and-operation-invocation-2026-11-03) |
| Program calls, bindings and inline bodies | [Owned bodies](archive/execution-platform-migration-2026-11-04.md#owned-inline-program-bodies-2026-11-03-recorded-2026-11-04), [binding admission](archive/execution-platform-migration-2026-11-04.md#binding-admission-and-bundled-interface-schemas-2026-11-04) |
| Root work budgets/submission admission | [Shared work admission](archive/execution-platform-migration-2026-11-04.md#root-wide-durable-work-admission-2026-11-04), [submission ownership](archive/execution-platform-migration-2026-11-04.md#admission-ownership-correction-and-recovered-platform-milestone-2026-11-03) |
| Profile permissions/frozen settings | [Owner profile admission](archive/execution-platform-migration-2026-11-04.md#owner-scoped-profile-admission-and-frozen-metadata-2026-11-04) |
| Root credential authority/renewal | [Workflow authority](archive/execution-platform-migration-2026-11-04.md#execution-bound-workflow-credential-authority-2026-11-04), [bounded renewal](archive/execution-platform-migration-2026-11-04.md#bounded-workflow-credential-renewal-2026-11-04) |
| Human Review and reviewer UI | [Review milestone](archive/execution-platform-migration-2026-11-04.md#human-review-native-execution-and-reviewer-ui-2026-11-03) |
| Trusted checks and CI reports | [CI reconciliation](archive/execution-platform-migration-2026-11-04.md#trusted-ci-dispatch-and-reconciliation-2026-11-03), [reports/intervention](archive/execution-platform-migration-2026-11-04.md#durable-ci-reports-and-audited-intervention-2026-11-03) |
| Earlier remote images/strict routing | [Engine adoption](archive/execution-platform-migration-2026-11-04.md#committed-run-engine-adoption-2026-10-30), [strict-label remote evidence](archive/execution-platform-migration-2026-11-04.md#final-strict-label-remote-evidence) |
| Latest recorded remote gap | [Execution ownership](archive/execution-platform-migration-2026-11-04.md#execution-domainapplication-ownership-2026-11-03): 35 passes, one OpenShell/Temporal setup error and four unreached child-owned environment cases; subsequent sources require rebuilt images |
| Native async actions/invitations | [Async actions](archive/execution-platform-migration-2026-11-04.md#native-async-action-migration-2026-10-30), [invitation notifications](archive/execution-platform-migration-2026-11-04.md#native-invitation-notifications-2026-10-30) |
## New evidence records

Write one focused `YYYY-MM-DD-<milestone>.md` per coherent milestone; update it until frozen.
Include invariants, commands/results, source/image identity, real versus simulated services, failures and unverified scope.
Retain durable results/source detail; verify temporary artifacts before relying on them.

Link records here and rewrite status/plan. Keep this index within 80 lines.
Never append new progress to the frozen ledger or load all records by default.
