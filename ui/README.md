# Lumora UI

> **v4-Final Target (`M7`):** The UI converges onto an exact 1:1 reflection of
> [ADR-0001](../docs/architecture/adr/0001-v4-program-model-and-runtime.md) (`K-12`):
> 4 Library tabs (**Programs | Operations | Resources | My Connections**), plus
> **Executions** Workbench, **Reviews** Inbox, and **Triggers** view, driven
> 100% by schema pickers (`/api/resources?provides=`, `/api/callables?contract=`).
> See [docs/plan.md](../docs/plan.md) for the `M7` cutover gate and
> [docs/architecture/README.md](../docs/architecture/README.md#5-unified-ui-and-live-execution-experience).

```text
  ┌────────────────────────────────────────────────────────────────────────┐
  │                       LUMORA 1:1 PRODUCT UI                            │
  ├──────────────────┬──────────────────┬─────────────────┬────────────────┤
  │  LIBRARY (4 Tabs)│  EXECUTIONS      │  REVIEWS        │  TRIGGERS      │
  │  1. Programs     │  • Resumable     │  • Durable HITL │  • Cron / Hook │
  │  2. Operations   │    live overlays │    inbox        │    / Stream    │
  │  3. Resources    │  • step#visit    │  • Exact-subject│  • Service     │
  │  4. My           │  • Budget meters │    previews     │    Principal   │
  │     Connections  │  • Child drill   │                 │    run_as      │
  └────────┬─────────┴──────────────────┴─────────────────┴────────────────┘
           │ Schema-Driven Discovery (Zero Hardcoded Categories)
           ├──▶ Ref[P]          ──▶ GET /api/resources?provides=<P>
           ├──▶ Slot[C]         ──▶ GET /api/callables?contract=<C>
           └──▶ ProgramSlot[C]  ──▶ GET /api/callables?contract=<C>&kind=program
```

## Implemented Checkpoints

The [review-evidence checkpoint](../docs/evidence/2026-11-07-review-evidence.md)
verifies source and admitted report previews before final approval in the actual
App, using controlled planning/coding and production checks. The
[authoring checkpoint](../docs/evidence/2026-11-08-program-authoring.md) adds UI-created
operation resources, dependency capture, incomplete drafts, process execution and
unchanged nested reuse. The [feature-authoring checkpoint](../docs/evidence/2026-11-08-feature-authoring.md)
adds a UI-created coder/designer/candidate/root and explicit Design/Engineering
revision adoption through controlled design revision, repair, final review and
retained evidence. [Live authored acceptance](../docs/evidence/2026-11-08-live-feature-authoring.md)
uses separate UI-created designer/coder resources and pinned Programs with real
OpenShell planning/coding, offline checks, exact pre-approval previews and fresh
retrieval after compute deletion. Browser gates build the production App with
`node tests/build-workspace-browser.mjs <temporary-directory>`; the superseded
isolated blueprint-dialog harness is removed.

Engineering publishes named completion choices with candidate schemas and frozen
check requirements. [Backend/native proof](../docs/evidence/2026-11-08-git-completion.md)
uses version 3 for direct file/nested Feature Git selection, repair and retained work;
choice-specific authoring/invocation and Git-source review browser acceptance remain open.

## Target Experience

Build on the current React Flow authoring canvas and existing design system,
resource pickers, inspectors and execution indicators. Aim for a spacious
canvas, clear hierarchy, restrained color/motion and readable status, with
configuration details revealed in context. Judge this through rendered browser
journeys, including keyboard use and reduced motion, not library choice alone.

The canvas belongs to the Program being composed (`lumora.graph@1`); called
Operations and Programs appear as typed `CallStep` blocks with local
`MatchRoute` / `RuleRoute` edges. In execution mode, start at the selected root
Program and support inline expansion and focused child inspection with
parent/root breadcrumbs, choosing the exact `step.uid#visit` occurrence and
attempt. Editing reusable work creates a draft/new revision; callers see a
`RevisionManifest` drift badge and adopt explicitly. Installed Python Programs
expose configuration and observed calls without an invented editable graph.

See [program-platform-development.md](../docs/program-platform-development.md)
for implemented behavior, [docs/plan.md](../docs/plan.md) for the `M7` UI
cutover plan, and [docs/status.md](../docs/status.md) for current facts.

## Building the UI

When building the UI, we work with a lock file so production builds stay
reproducible. If a dependency changes, regenerate the lock file cleanly and
resolve all package/module issues prior to merging into `main`.

### Development

Use Node 22+ and the package-manager version declared in `package.json`:

```sh
cd ui
pnpm install --frozen-lockfile
PLATFORM_HOST=http://127.0.0.1:8002 IDENTITY_HOST=http://127.0.0.1:13456 pnpm start
pnpm build
```

`/api` targets the platform FastAPI API. `/identity/api` targets Identity's `/api`.
Both use the browser's same-origin signed session. Production nginx uses the same
paths, with `PLATFORM_IP`/`PLATFORM_PORT` and `IDENTITY_SVC_IP`/`IDENTITY_SVC_PORT`.
Administration and transparency consent use the platform API.

## Verification

```sh
node_modules/.bin/tsc --noEmit -p tsconfig.json
node tests/run-api-contracts.mjs contracts
node_modules/.bin/vite build
```

Native TypeScript client and actual-App browser scenarios are documented in
[platform/tests/README.md](../platform/tests/README.md). A successful build alone
is not browser acceptance. See [UI ownership](ARCHITECTURE.md) and
[docs/architecture/README.md](../docs/architecture/README.md).
