# Nested Program authoring — 2026-11-14

Step C implementation progress, based on commit `080d5715` plus the current
uncommitted changes. C8 is not yet accepted.

The existing graph editor can create inline bodies from the coordinator catalog.
Declared custom dependencies can select an owned body as well as a pinned Program.
The Program editor navigates owned dependency paths with breadcrumbs and reuses
its graph/configuration, placement and contract editors. It saves the entire root
draft; it does not publish helper Programs. Pinned revisions cannot be traversed
as editable bodies. Resource capture requests carry the active body path.

Presentation has recursive `children` keyed by dependency identity. Layouts stay
outside executable definitions; same-named nodes in different bodies are independent.
Removed/replaced owned targets have their child layouts pruned. Runtime and receiver
contracts are unchanged.

Verification:
- UI contract suite passed, including mixed body edits, unchanged siblings/pins,
  rejected pinned/prototype paths, nested Resource selection and independent layouts.
- TypeScript `tsc --noEmit --incremental false` passed.
- Owned Program application suite: 6 passed in 0.08s; includes draft layout roundtrip
  and unchanged published revision after a presentation-only edit.
- Production Vite build passed in 4.20s. Warnings: circular vendor/react-vendor
  chunks, mixed dynamic/static authClient imports, and chunks above 500 kB.
- Initial TypeScript check found missing new props in an existing test and missing
  descriptor IO fields in the added test; both corrected before final typecheck.

Still required: broader inline Map/Repeat/Choose/Wait browser authoring, production
HTTP nested-layout persistence acceptance, full UI accessibility/visual refinement,
waits/resumable observation, graph overlays and matched remote acceptance. No paid
calls, remote image builds or broad infrastructure matrices ran for this UI change.
The observation failure-policy and active-retention concerns from the architecture
review remain open within Step C; they have not been silently marked resolved.


## Actual browser checkpoint

The reusable `ui/tests/nested-program-browser.mjs` scenario passed in headless
installed Chrome through the production App, signed-session FastAPI, dedicated
Mongo/Redis, Local coordination and the installed typed Operation. It creates a
graph containing an owned graph and a pinned published graph, configures bindings,
saves/publishes, reloads, reopens the owned canvas, invokes revision 1 and follows
two actual occurrence child links. Leaf result contains `typed:middle:nested-proof`;
its `typed-work` occurrence is completed. No browser page errors were observed.

Accepted Program: `a68e77dd-5632-490c-8f6c-543316a02f8c`, revision 1.
Root execution: `963bcbd0-cf96-4b43-8042-b22f21e2ac12`.
[Leaf workbench screenshot](assets/2026-11-14-nested-execution.png) was visually
inspected. The fixture disables reviews, so its workbench reports review observation
unavailable; this does not constitute Human Review acceptance.

The initial browser run encountered the existing first-use disclosure, then exposed
a missing explicit accessible name on the inline selector, now fixed. An initial
scenario supplied `text` to a pinned graph expecting `name`; execution failed with
a contract error. The final authored scenario uses the declared graph binding.
Reload selects the canvas block before editing; occurrence assertions include its
rendered ordinal. Failed test attempts were terminal before corrected runs.

No receiver code or engine contract changed. This is graph nesting acceptance,
not full C8, Map/Repeat/HITL browser acceptance, Temporal or remote-image evidence.
Source/test delta SHA-256: `0965c94203ace4de38b1f70d676a30d1cb7aa32f136fcd270de7aa5b3f17e260`.
