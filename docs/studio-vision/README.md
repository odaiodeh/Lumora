# Lumora Studio — Product & UX Vision (Saved Blueprint)

> **Status:** Design & interactive UX prototype captured (`2026-12-10`) so we can focus on Lumora Core first and return directly to this North Star without losing any decisions.
>
> **Interactive UX Mockup:** Open [`studio-prototype.html`](./studio-prototype.html) directly in any browser (`open docs/studio-vision/studio-prototype.html`) — zero build step, zero external dependencies.

---

## 1. North Star: Lumora Studio as Your Multi-Harness Cockpit & Mix Lab

Lumora Studio is a calm, high-leverage **Developer Cockpit & Mix Lab** built natively on Lumora v4's core primitives (`lumora.sdk`, `lumora.catalog`, `lumora.resources`, `lumora.operations`, `lumora.programs`, `lumora.connections`, `lumora.budgets`, `lumora.admissions`, `lumora.policy`, and `RE-09` Zero-Vault `AttemptGateway`).

It unifies **three daily engineering modes** inside one serene, keyboard-first surface:
1. **Fleet Operations (`Zoom 1`):** Run and oversee parallel features across local worktrees, durable K8s pods, and OpenShell sandboxes — with live micro-USD budgets, revision scorecards, Zero-Vault Connections, and Subscriptions.
2. **Visual Co-Design & Live Control (`Zoom 2`):** Design, remix, test-drive, and steer `lumora.graph@1` Programs with a persistent **Conductor** powered by swappable ACP harnesses (`Claude Code ⇄ Codex ⇄ Gemini`), backed by **5 in-place Lenses** (`Calm`, `Debug`, `Heat`, `Budget`, `Trust`).
3. **Isolated Pod Dive-In (`Zoom 3`):** Drop directly into any running local worktree or remote K8s/OpenShell step attempt over `AttemptGateway` inside an unmistakable **amber-hatched sandbox frame** — steer it directly, then press `Esc` to snap back to the exact node.

---

## 2. Core Harness Architecture: ONE Protocol Layer (`ACP` + `MCP`), TWO Isolated Uses

Using **ACP (Agent Client Protocol)** + native harness adapters (`codex app-server`, `claude agent sdk`, ACP bridges) lets Lumora Studio exploit every frontier coding harness without lock-in — while keeping strict runtime isolation between the **Studio brain** and **Program execution**:

```text
                        ┌──────────────────────────────────────────────┐
                        │   Shared Harness Transport & UI Renderer     │
                        │   (ACP Client · Codex · Claude · Gemini)     │
                        └──────────────────────┬───────────────────────┘
                                               │
                 ┌─────────────────────────────┴─────────────────────────────┐
                 ▼                                                           ▼
  ┌────────────────────────────────────────┐      ┌────────────────────────────────────────┐
  │ 1. THE STUDIO CONDUCTOR (Local Daemon) │      │ 2. INSIDE PROGRAMS (Step Operations)   │
  ├────────────────────────────────────────┤      ├────────────────────────────────────────┤
  │ • User swaps ANY ACP harness in 1 click│      │ • Runs inside Retained Environment     │
  │   (Claude Code ⇄ Codex ⇄ Gemini)       │      │   (Local worktree / K8s / OpenShell)   │
  │ • Studio injects `lumora-studio-mcp`   │      │ • Packaged as `codex.run@1`,           │
  │   into `session/new(mcpServers=[...])` │      │   `claude.run@1`, `acp.run@1`          │
  │ • Authors Programs, Tier-2 SDK Ops,    │      │ • Governed by RE-09 Zero-Vault,        │
  │   Connections & steers live runs       │      │   EgressAuthProxy & BudgetLedger       │
  │ • Uses local harness auth and NEVER    │      │ • Click/Enter ("Dive In") opens THIS   │
  │   debits a Run's BudgetLedger          │      │   attempt in the amber-hatched frame   │
  └────────────────────────────────────────┘      └────────────────────────────────────────┘
```

---

## 3. Final Converged UX Layout & Aesthetic Grammar

**Design ethos:** *Linear + Figma + a hardware synth* — zero dashboard clutter, calm by default, progressive disclosure over permanent panels.

```text
  ┌───────────────────────────────────────────────────────────────────────────────────┐
  │ [Logo] [⌘B] [1|2|3]  triage-pr [@r3] [▶ Run]          [$0.42/$2.00] [Inbox 2] [⌘K]│
  ├──────────────────┬────────────────────────────────────────────────────────────────┤
  │ CONDUCTOR        │  Zoom 2 · Calm Assembly Canvas (dot-grid)                      │
  │ THREADS      [+] │                                                                │
  │  💬 Steer triage │     [● local · 0ms]     ╭─── ◇ k8s_repo · shared env ▾ ───╮    │
  │     Claude · r3  │                         │         repeat@1 · Claude       │    │
  │  💬 Build DB [D] │      ( plan ) ─────────▶│ ( implement ) ◀──▶ ( review )   │─▶( ship_pr )
  │     Codex · DRAFT│                         ╰─────────────────────────────────╯    │
  │  💬 Review [pick]│                                                  [● Calm ▾]    │
  │     Gemini       ├────────────────────────────────────────────────────────────────┤
  │                  │  Conductor Thread · Steer triage-pr   [⇄ Claude Code] [⌄ ⌘K]   │
  │ LIVE RUNS    [+] │  You: Add a migration safety check before ship_pr...           │
  │  ● triage-pr     │  Claude: Ready to hot-patch at next Claim-Check boundary.      │
  │  ● search-ui     │  [✓ lumora.inspect_run(triage-pr) · @r3]                       │
  │  ▶ webhook-race  │  [+ Apply migration patch] [Cap → $4.00] [Resolve Inbox]       │
  │ ──────────────── │  [ Message Claude Code in this Conductor thread…          ][↑] │
  │ ⊞ Floor    3     │                                                                │
  │ ▤ Library  3     │  (On wide displays >= 1200px: docks side-by-side with canvas;  │
  │ 🔒 Envs    RE-09 │   collapses to a 1-line strip with ⌘K for full-bleed focus.)   │
  └──────────────────┴────────────────────────────────────────────────────────────────┘
```

### Key Layout Decisions Locked In
1. **Lenses off the toolbar → tiny canvas-corner switcher:** Users stay in `Calm` mode most of the time, so giving 5 lens buttons permanent top-bar space wasted visual weight. Lenses live in a compact floating corner pill (`● Calm ▾`) while keeping instant `C / D / H / B / T` keyboard shortcuts.
2. **Conductor Threads separated cleanly from Live Runs:**
   - **Conductor Threads** own persistent multi-turn conversations (designing new mixes, experimenting with unsaved drafts, tuning revisions, or steering runs), each with its own ACP harness (`Claude Code ⇄ Codex ⇄ Gemini`) and conversation history.
   - **Live Runs** sit underneath as active/paused factory executions. Selecting a thread focuses its linked draft/run on the canvas; selecting a run focuses its bound thread.
3. **Calm-by-default attention economy:**
   - *Silence while green:* running executions show only a subtle heartbeat pip and hairline micro-USD meter — zero scrolling terminal noise fighting for attention.
   - *Interrupt only for taste or safety:* all human decisions (`human_review` scorecards, `Effects.UNSAFE` / `MediationGate` approvals, budget caps) funnel into one keyboard-triaged **Action Inbox** that vanishes completely once empty.

### Unmistakable Visual Grammar (Runtime Semantics, Never Decoration)
- **Solid crisp border** → local / deterministic / verified state.
- **Dashed cyan/slate enclosure** → remote **Retained Environment** (`k8s_repo`, `openshell`) showing which steps share one warm filesystem with zero re-cloning.
- **Dashed green enclosure** → local **Retained Environment** (`worktree`, 0ms local disk).
- **Diagonal amber-hatched frame** → **Zoom 3 Sandbox Dive-In** (you are steering an isolated `AttemptGateway` pod/attempt, *never* your local Conductor — eliminating accidental cross-talk).
- **Dashed blue ghost node** → ephemeral **`DRAFT` / Conductor Patch** preview before Test Drive or Promotion to immutable `@rN`.
- **Gold ring / badge** → active step or human-attention gate (`Action Inbox`, `MediationGate`, tournament pick).

---

## 4. Spatial Zoom Levels (`1` / `2` / `3`) & 5 In-Place Lenses

### Keyboard Rhythm (Zero Tab Fatigue)
| Shortcut | Behavior |
| --- | --- |
| `1` / `2` / `3` | Jump directly between Zoom 1 (Floor), Zoom 2 (Canvas), and Zoom 3 (Sandbox Dive-In) |
| `Enter` | Dive deeper into the selected lane or active node |
| `Esc` | Always step one level back out: close menu/popover → exit Zoom 3 Dive-In → reset non-Calm lens to `Calm` → zoom out `2 → 1` |
| `C` `D` `H` `B` `T` | Switch Zoom 2 Canvas Lens in place (`Calm`, `Debug`, `Heat`, `Budget`, `Trust`) |
| `⌘B` | Collapse/expand Left Rail (Conductor Threads + Live Runs) |
| `⌘K` | Collapse/expand Conductor Thread pane |

### Zoom 1 — Factory Floor (`1`) — Fleet Operations
Context-adaptive top switcher morphs to **`Runs · Library · Envs & Vault`**:
- **Runs:** All active local & cloud runs plus unsaved drafts with pipeline pips, placement slug, status, and live micro-USD spend. Clicking any card zooms smoothly to `2`.
- **Library:** Immutable versioned Programs (`@rN` `RevisionManifest`s) with **Revision Scorecards** (avg cost, 1st-pass rate, `% vs @r(N-1)`), plus 1-click **`Draft`** (remix) and **`Run`** (launch).
- **Envs & Vault:** Execution profiles (`Local worktree`, `K8s pod`, `OpenShell pods`), Zero-Vault **`My Connections`** (`EgressAuthProxy` + `MediationGate`, zero static pod secrets), and active **`Subscriptions` (`DP8`)**.

### Zoom 2 — Assembly Line Canvas (`2`) — Spatial Graph + 5 Lenses
Every runtime question projects **in place** onto the exact same nodes with **zero layout shift**:

| Lens | Key | What Projects Onto the Nodes & Canvas |
| --- | --- | --- |
| **Calm** | `C` | Clean graph topology, Retained Environment enclosure, `repeat@1` loop arc, subtle `Dive into <Agent> ↵` hint on the active node |
| **Debug** | `D` | Step durations, loop cycle (`c1`), active breakpoint marker, and 1-click **`Fork from <step> (Claim-Check) ↗`** time-travel branching |
| **Heat** | `H` | Latency/bottleneck glow highlighting peak nodes vs completed fast steps |
| **Budget** | `B` | Exact micro-USD spend per node, total µUSD, and optimization delta (`−34% vs @r(N-1)`) |
| **Trust** | `T` | Per-node effect/mediation posture (`Effects.SAFE`, `writable · EgressAuthProxy`, `UNSAFE · MediationGate`) + `RE-09 Zero-Vault · 0 pod secrets` banner |

Direct canvas interactions:
- Click the **Retained Environment enclosure pill** (`◇ k8s_repo · shared env ▾`) to switch placement (`Local worktree` / `K8s pod` / `OpenShell pods`).
- Click any **node** to enter Zoom 3 Sandbox Dive-In for that step.
- In **`DRAFT`** mode, caption surfaces **`Test Drive ($0.40)`** and **`Save to Library`**; in **Published Run** mode, caption surfaces **`+ Remix Draft`** and **`Dive In ↵`**.

### Zoom 3 — Hatched Sandbox Dive-In (`3` or Click/Enter on a Node)
- Replaces the workspace stage with the **amber-hatched `AttemptGateway` frame**.
- Streams live step attempt telemetry (`env`, `diff`, `test`, `agent`) and provides a dedicated steering prompt bound strictly to that isolated pod/worktree attempt.
- Pressing `Esc` or `Back` snaps immediately back to the exact node on Zoom 2.

---

## 5. The Killer Flywheel: `Interactive R&D → Live Scratchpad (DRAFT) → Library (@rN)`

Studio lets developers invent new Programs, Tier-2 Ops, and Zero-Vault Connections and **test them live before touching the immutable Program Library**:

1. **Interactive R&D in a Conductor Thread:** Brainstorm or solve a hard workflow problem ad-hoc with Claude Code, Codex, or Gemini right inside Studio.
2. **Crystallize to Unsaved `DRAFT`:** Tell the Conductor *"crystallize this into a Draft."*
   - Conductor reads the session trace, authors & unit-tests any missing deterministic check as a **Tier-2 `lumora.sdk` Operation**, wires required **Zero-Vault Connections**, validates edge types through **`ShapeRuleEngine`** / **`ContractAdapter`**, and materializes **dashed `DRAFT` nodes** on Zoom 2 (never polluting Library yet).
3. **Test Drive Live:** Click **`Test Drive ($0.40)`** (or ask Conductor) to execute the unsaved draft under a tight `BudgetLedger` cap — watch live execution across all 5 Lenses and tweak interactively.
4. **Promote to Library (`@r1`):** Only when verified do you click **`Save to Library`** — solidifying dashed nodes into an immutable `RevisionManifest` ready to fan out across parallel lanes or nest as a composable Sub-Program node.

---

## 6. Exploiting All 5 Lumora Core Superpowers

| # | Core Superpower | How Studio Surfaces It (Zero Extra Chrome) |
| --- | --- | --- |
| **1** | **Hybrid Local ↔ Cloud Placement** | Step 1 (`plan`) carries a `● local · 0ms` pill outside the dashed `◇ k8s_repo · shared env ▾` enclosure. Click the enclosure (or ask Conductor) to switch between `Local worktree`, `K8s pod` (Temporal durable, close-laptop safe), and `OpenShell pods`. |
| **2** | **Adversarial Multi-Harness Loops** | Distinct harnesses (`implement` Codex → `$0` deterministic verification → `review` Claude/Gemini) share one Retained Environment linked by a `repeat@1` arc. Zero self-grading. |
| **3** | **Tournament Mode (`map@1`)** | A `map@1` Program fans out competing harnesses (Codex, Claude, Gemini) into child-owned OpenShell pods converging on `select`, feeding a 1-click comparative scorecard in the **Action Inbox**. |
| **4** | **Zero-Vault Autonomy (`RE-09`)** | `Trust` lens (`T`) surfaces `Effects.SAFE`, `EgressAuthProxy`, and `Effects.UNSAFE · MediationGate` locks in place; `Envs & Vault` manages `My Connections` with zero static secrets inside pods. |
| **5** | **Optimization Lab** | `Budget` lens (`B`) shows exact micro-USD per node and revision deltas; `Library` compares revision scorecards; `Debug` lens (`D`) exposes 1-click **`Fork from <step> (Claim-Check) ↗`**. |

---

## 7. Mid-Run Mutations & Omnipotent Conductor (`lumora-studio-mcp`)

Because Lumora v4 pins runs to immutable `RevisionManifest`s for deterministic Temporal replay ([ADR-0001](../architecture/adr/0001-v4-program-model-and-runtime.md)), live mid-run steering stays 100% sound under the hood:

- **Checkpoint Fork-and-Continue:** Asking the Conductor *"insert a migration check before `ship_pr`"*, *"swap the reviewer to Gemini"*, or *"move remaining steps to K8s"* executes an atomic pause at the next step boundary, preserves all completed Claim-Check outputs intact, patches only downstream graph/placement/model configuration, and resumes seamlessly.
- **Planned Narrow `lumora-studio-mcp` Tool Surface** (wrapping existing FastAPI / Control Plane services for Studio's local ACP Conductor):
  - **Discovery & Authoring:** `inspect_catalog`, `new_draft`, `crystallize_draft`, `patch_draft`, `test_drive_draft`, `publish_program`
  - **Execution & Live Steering:** `launch_program`, `inspect_run`, `checkpoint_patch_run`, `fork_from_step`, `set_placement`, `set_budget`
  - **Human-in-the-Loop Governance:** `list_inbox`, `resolve_inbox_decision` (`human_review` / `MediationGate`)

---

## 8. When We Return to Build This: Incremental Path Over Existing v4 UI

This vision evolves directly on top of the existing 6-layer lower-triangular DSM UI in [`ui/client/src/features/studio/`](../../ui/client/src/features/studio/StudioView.tsx) and respects [ADR-0001..0003](../architecture/adr/README.md):

| Existing v4 Module | Role in Studio Vision |
| --- | --- |
| [`GraphCanvasStage.tsx`](../../ui/client/src/features/studio/GraphCanvasStage.tsx) + [`CallStepNode.tsx`](../../ui/client/src/features/studio/CallStepNode.tsx) + [`RouteEdge.tsx`](../../ui/client/src/features/studio/RouteEdge.tsx) | Evolves into **Zoom 2 Calm Canvas + 5 in-place Lenses** + Retained Environment visual enclosures + dashed `DRAFT` ghost nodes |
| [`ProgramEnvironmentsPanel.tsx`](../../ui/client/src/features/studio/ProgramEnvironmentsPanel.tsx) + [`StepEnvironmentSection.tsx`](../../ui/client/src/features/studio/StepEnvironmentSection.tsx) | Backs the clickable enclosure placement popover (`Local worktree` / `K8s pod` / `OpenShell pods`) & Zoom 1 **Envs & Vault** |
| [`BudgetHud.tsx`](../../ui/client/src/features/studio/BudgetHud.tsx) + [`useLiveExecution.ts`](../../ui/client/src/features/studio/useLiveExecution.ts) | Feeds the hairline top-bar micro-USD meter, `Budget` lens, Zoom 1 live fleet pips, and resumable `?after_cursor=` streams |
| [`StudioToolbar.tsx`](../../ui/client/src/features/studio/StudioToolbar.tsx) + [`StudioView.tsx`](../../ui/client/src/features/studio/StudioView.tsx) | Evolves into the hairline 44px bar (`[1][2][3]` + context-adaptive chrome), collapsible Left Rail (`⌘B`), and bottom-right compact Lens pill |
| **Net-New #1:** `lumora-studio-mcp` | Thin MCP server over existing Control Plane endpoints (`callables`, `programs`, `admissions`, `budgets`, `connections`, `reviews`) |
| **Net-New #2:** Local ACP Conductor Bridge + Shared ACP Session Renderer | Powers both the **Conductor Thread pane** (local daemon) and **Zoom 3 Hatched Sandbox Dive-In** (streamed over `AttemptGateway`) |

### Suggested Build Sequence (After Lumora Core Work)
1. **V1:** Implement `lumora-studio-mcp` (narrow ~10-tool contract over Control Plane) + Local ACP Conductor Bridge (`Claude Code ⇄ Codex ⇄ Gemini`).
2. **V2:** Add `DRAFT` scratchpad lifecycle (`Interactive R&D → Crystallize → Test Drive → Save to Library`) + Shared ACP Session Renderer.
3. **V3:** Port [`StudioView.tsx`](../../ui/client/src/features/studio/StudioView.tsx) to the 3-Zoom layout (`Floor / Library / Vault` → `Calm Canvas + Corner Lens Pill` → `Hatched Dive-In`) + collapsible Conductor Threads rail.
4. **V4:** Add atomic **Checkpoint Fork-and-Continue** mid-run patching and `Debug` lens Claim-Check `Fork from <step>`.
