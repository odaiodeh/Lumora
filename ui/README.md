# Lumora Studio UI (`v4-Final`)

The Lumora UI is a 1:1 **Developer Cockpit Studio** reflection of
[ADR-0001](../docs/architecture/adr/0001-v4-program-model-and-runtime.md) (`K-12`),
[ADR-0002](../docs/architecture/adr/0002-trust-connections-and-zero-vault.md), and
[ADR-0003](../docs/architecture/adr/0003-hierarchical-execution-budgets.md).

```text
  ┌────────────────────────────────────────────────────────────────────┐
  │                 DEVELOPER COCKPIT STUDIO (v4-Final)                │
  ├────┬───────────────────────────────────────────┬───────────────────┤
  │ R  │  Top HUD: Program · Drift · Mode Switch   │  Contextual       │
  │ A  │   [ Design | JSON Draft | Live Run ]      │  Right Inspector  │
  │ I  │                                           │  • CallStep / Ref │
  │ L  │   Edge-to-Edge Dot-Grid @xyflow/react     │  • ShapeRule live │
  │    │   • Typed CallStep (OP/PROGRAM/REVIEW)    │  • Match/Rule     │
  │ •S │   • Clickable MatchRoute/RuleRoute loops  │    loop guards    │
  │ •I │   • Live step.uid#visit & Budget HUD      │  • Tool approvals │
  │ •L │   • Resumable ?after_cursor= stream       │                   │
  │ •T │   • Cmd+K Command Palette                 │                   │
  └────┴───────────────────────────────────────────┴───────────────────┘
```

## Surfaces

- **Studio & Live Runs:** Unified in-place `Design | JSON Draft | Live Run` mode switch
  on one spatial `@xyflow/react` graph. Supports typed `CallStep` authoring, Program
  **Environments** (`Owned` from operator execution profiles via `GET /api/execution-profiles`
  or `Imported` from parent) with per-step target environment selector & child
  `environment_imports` mapping, inline `+ Add Step` callable picker
  (`GET /api/callables?contract=<C>`), clickable `MatchRoute` / `RuleRoute`
  bounded-loop edges (`max_steps`), live `ShapeRule` evaluation
  (`POST /api/operations/{key}/shape`), `RevisionManifest` drift badges + 1-click
  republish + explicit child revision adoption, read-only Python Program config,
  in-place `step.uid#visit` overlays, parent/child drill-down breadcrumbs, resumable
  `?after_cursor=` streams with gap resync, inline mediated tool approvals, and a
  floating micro-USD `ExecutionBudget` HUD.
- **Action Inbox:** Unified triage for mediated tool approvals (`Effects.UNSAFE` /
  `Mediation.FULL`), exact-subject Human Reviews (`GET /api/reviews/inbox`),
  `NEEDS_REAUTH` OAuth alerts, and revision drift alerts.
- **4-Tab Library (`Programs | Operations | Resources | My Connections`):**
  Schema-driven `Ref[P]` pickers (`GET /api/resources?provides=<P>`), masked
  `[redacted]` Tier-2 secret preservation, inline `.probe()` Test Connection, and
  OAuth 3LO Connect / Reauthorize / Revoke flows.
- **Triggers (`Subscriptions`):** Create, pause, resume, delete, and test-dispatch
  `cron`, `webhook` (HMAC-SHA256), and `stream` subscriptions pinned to `Program@rev`
  under owner-scoped `svc:*` `ServicePrincipal`.

## Development & Build

Use Node 22+ and pnpm (`packageManager` in `package.json`):

```sh
cd ui
pnpm install --frozen-lockfile
PLATFORM_HOST=http://127.0.0.1:8000 pnpm start
pnpm run build
```

All HTTP traffic routes through `ControlPlaneClient` with configurable `baseUrl`
(`VITE_CONTROL_PLANE_URL` or `window.__LUMORA_CONFIG__`, defaulting to same-origin
`""`) and optional auth headers. See [UI Architecture](ARCHITECTURE.md) and
[docs/status.md](../docs/status.md).

## Verification

```sh
cd ui
pnpm run typecheck
pnpm run test:arch
pnpm run test:unit
pnpm run test:contracts
pnpm run build
pnpm run test:e2e
```
