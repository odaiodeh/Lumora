# Wait lifecycle and child call keys — 2026-11-14

Step C progress on commit `080d5715` plus the current uncommitted worktree.
The application models add message_wait/timer kinds and timed_out status.
ObservedOperations wraps native sleep/receive without introducing a scheduler.
It publishes kind/lifecycle only, excluding channel names and payloads. Timeout,
receipt and cancellation are distinguished. A secondary publication failure while
recording exceptional wait termination adds a safe note and preserves the original
exception; general observation publication failure policy remains open.

Child occurrences record the runtime's explicit call key independently of dependency
name and actual child execution ID. The existing workbench adds a call-key column;
Map item and Repeat iteration keys can be read without guessing from native IDs.
Native graph retry backoff is now visible as a timer occurrence.

Program worker contract is `lumora-program-v13`; request format remains v10.
Current source requires matched workers/receivers; remote images remain pending.
Earlier browser/remote evidence retains its original worker/source scope.

Verification:
- Focused projection/native-call/composition/architecture gate: 47 passed in 7.26s (final
  command selects test_occurrence_projection.py, test_occurrences.py,
  test_composition.py and test_boundaries.py).
- Native wait lifecycle cases cover pending snapshot, message receipt, timeout,
  cancellation and exclusion of private channel/value data. Map composition asserts
  distinct item-0/item-1/item-2 call keys across thread/process cases. Retry coverage
  checks its extra completed native timer and distinct failed invocation attempts.
- One real Temporal ADLC approval/thread API/worker restart and seven-descendant
  replay case passed in 15.00s (5 deselected). Uses dedicated Mongo/Redis/Temporal.
- TypeScript and UI contract suite passed; focused import/undefined-name/syntax
  lint and diff whitespace passed. Production UI build passed in 4.11s, with
  existing circular vendor chunks, mixed authClient imports and large-chunk warnings.
- Initial failures exposed updated retry totals and missing test-only coordinator
  registration. Assertions/fixture wiring were corrected; production behavior was
  not hidden or narrowed to satisfy the prior counts.

Not complete: v13 actual-browser rendering, resumable application updates,
graph overlays, full archived retention, broader recovery/remote matrices and
complete publication failure policy. C8 remains unchecked.
Source/test delta SHA-256: `2bbbba115c9b96d94d177a6177024f714f17024793030c4c3b743bbb9aba111c`.
