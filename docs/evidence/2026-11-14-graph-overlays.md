# Published execution graph overlays — 2026-11-14

Completion of the graph-overlay checkpoint interrupted by the requested pause.
Base commit `080d5715` plus current uncommitted changes; the broader goal remains
paused. C8 and the full coordinator milestone remain unchecked.

## Ownership and semantics

ExecutionGraph reuses React Flow in the existing workbench. The authorized published
revision must match the execution's Program ID, revision and content digest, and its
owned body_path must resolve without traversing pinned dependencies. It never loads
mutable draft topology for historical inspection. Custom coordinators keep their
actual calls/waits view rather than an invented executable graph.

Graph status comes from latest retained graph occurrences by ordinal, distinguishing
retry/loop occurrences. Timer/custom calls cannot overwrite a graph step. Missing
observations remain unknown. Edges describe possible routes, not proven traversals.
The view is read-only, has no scheduling policy or credential resolution, and includes
an expandable text list with keyboard-accessible child links. Layout is currently
deterministic authored order; it does not preserve old draft canvas positions.

## Verification

TypeScript and UI contracts cover exact revision/digest identity, owned traversal,
rejection of pinned traversal, out-of-order occurrence pages, retries/loops, ignored
timer calls and absent observations. The matched production App browser bundle built
in 4.16s (`workspace-browser-B8N8yIWT.js`). Existing warnings: circular vendor chunks,
mixed static/dynamic authClient imports and chunks above 500 kB.

Final checkpoint checks after the pause: TypeScript and UI contracts passed; the
production UI build passed in 4.44s with the same warning categories. Diff whitespace
checks passed. No production source edits were needed to finish this checkpoint.

Five real headless installed-Chrome scenarios passed with signed-session FastAPI,
dedicated Mongo/Redis, Local Run Engine coordination and the deterministic typed
Operation. All use Program v13 source. No production source changed during the gate.

| Scenario | Verified | Root execution |
| --- | --- | --- |
| Nested graph | create/save/publish/reload, owned canvas, root/child/leaf graph overlays and actual drill-down | `2f9f84d9-838a-4844-9b52-23e1794f51ff` |
| Map | two results, item-0/item-1 cells and actual children | `a83ebf05-0acb-41fa-90ec-18241269254f` |
| Repeat | two bounded iterations, iteration-0/iteration-1 cells | `f7872fb5-d9f5-4dc3-9965-05614d94434c` |
| Choose | selected declared child and result | `34e5e039-656f-4549-aede-ef4579319772` |
| Wait | native timeout, message_wait row and timed_out cell | `ab45a69e-8acd-4832-9512-00608cbadd4e` |

All scenario processes exited successfully, with no browser page errors. After the
pause, the final pending outputs confirmed Choose and Wait had completed before
shutdown. The owned fixture exited gracefully and removed database
`lumora_program_browser_1476539675564507b6cd51f28a7ad844`; its API log confirms completed
shutdown. No shared containers were stopped.

Visually inspected screenshots:
- [Leaf graph status](assets/2026-11-14-v13-graph.png)
- [Map item keys](assets/2026-11-14-v13-map.png)
- [Wait timeout](assets/2026-11-14-v13-wait.png)

The fixture disables review services, so the workbench explicitly reports review
observation unavailable; this does not prove Human Review behavior. Screenshots
also expose remaining product refinement such as long identity labels. This gate
uses mostly single-step graphs; it does not establish large-graph layout quality.

Resumable updates, full archived retention, general snapshot-publication failure
policy, live pending/disconnected browser transitions, broad retry/parallel graph
visual acceptance, matched remote images and full UI polish remain open. Earlier
47-test native/architecture and selected Temporal replay evidence is recorded in
[the v13 observation checkpoint](2026-11-14-wait-observation.md); it was not rerun
for these UI-only overlay additions.

Source/test delta SHA-256: `dfdfecffc975bd8ff217316d66890268cd8b6c0ed8b5ad605c7a0debd54e330f`.
