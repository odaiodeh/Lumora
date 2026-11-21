# Inline controls: actual browser acceptance — 2026-11-14

Step C checkpoint, not complete C8 or overall acceptance. Uses commit `080d5715`
plus current nested-authoring changes. Production App assets are the matched
`workspace-browser-AkXTbZ-p.js` build used by the graph browser checkpoint;
there were no production edits during these four browser scenarios.

`ui/tests/control-program-browser.mjs` exports a caller-owned Playwright scenario.
It creates a graph, inserts an owned control, configures it, and (except Wait)
creates an owned graph body calling the pinned `browser-map-body@1` graph.
All authoring/publication/invocation uses actual UI actions. The body invokes the
installed deterministic typed Operation with its transitively constructed dependency.
The signed-session FastAPI, Mongo, Redis and Local Run Engine are real; external
identity is the owned fixture. Paid providers and remote receivers are not used.

All four scenarios passed in installed headless Chrome with no page errors:

| Control | Verified behavior | Root execution |
| --- | --- | --- |
| Map | concurrency 2, maximum 2 items; distinct first/second results and two actual child links | `a0a792c1-bb83-42e9-9220-3c132332ef42` |
| Repeat | bound 2, explicit false completion projection; `limit_reached`, two iterations and distinct child links | `158472a8-bdfc-4f97-b863-e1d5494fe719` |
| Choose | declared yes -> body binding; selected result and one actual child link | `2b9f2efc-b824-479e-b96c-6dca16b44ef9` |
| Wait | configured channel and 0.1-second native deadline; `timed_out`, no invented body calls | `df52bc55-e1c7-4546-90a4-c3ec973b5cfe` |

The existing nested graph browser scenario separately proves saved-draft reload,
owned-canvas reopening and drill-down to the leaf Operation. These controls prove
ordinary graph -> custom -> graph -> graph composition through the same authoring
and execution system, with no separately published control/helper library entries.

The fixture intentionally disables Review services; its shared workbench reports
review observation unavailable. This checkpoint does not certify Human Review,
message receipt after a durable wait, satisfied Repeat exit, remote placement,
Temporal replay, attempt/iteration labels, graph overlays or accessibility completeness.
Logical child sites still display `body`; item/iteration keys need explicit display.
The bounded snapshot is not a complete archived event stream. C8 remains unchecked.

Source/test delta SHA-256: `aacf7ebf3cb0d4fe04b09bb9b51165e5ac9e2efaf4b1e7c98b2bb5c949cfc766`.
Browser source ownership and cleanup follow the existing test skill; only the owned
fixture processes/database are removed, and dedicated shared services remain running.
