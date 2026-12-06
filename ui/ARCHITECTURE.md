# UI Architecture (6-Layer Strictly Lower-Triangular DSM)

`ui/client/src/` enforces a clean-slate, hexagonal, 6-layer lower-triangular
Design Structure Matrix (DSM) verified mechanically by `ui/tests/architecture.test.ts`:

```text
  Rank 1: contracts/  Pure TypeScript + Zod v4 wire schemas (zero React/HTTP)
  Rank 2: ports/      Narrow ControlPlanePort & ExecutionStreamPort (<- 1)
  Rank 3: adapters/   ControlPlaneClient & ResumableExecutionStream (<- 1, 2;
                      in-memory test doubles live strictly in ui/tests/support/)
  Rank 4: domain/     lumora.graph@1 <-> @xyflow/react codec, Dagre layout,
                      schema Ref[P]/Slot[C] form resolver, micro-USD
                      formatters, loop/drift validation (<- 1 only; zero React)
  Rank 5: features/   Vertical slices: studio/, library/, inbox/, triggers/,
                      palette/, shared/ (<- 1, 2, 4; NEVER imports adapters/)
  Rank 6: shell/      ActivityRail, StudioShell, App.tsx composition root
                      wiring ControlPlaneClient & ExecutionStreamPort (<- 1..5)
```

## Non-Negotiable UI Boundaries

- **Single Transport Boundary:** Zero `fetch()` or `axios` calls outside `adapters/`.
  `ControlPlaneClient` accepts configurable `baseUrl` and async auth headers so
  future native desktop packaging works without changing feature code.
- **Zero Legacy v3 Symbols:** All legacy v3 stores, blueprint editors, category
  pickers, `$ref:` strings, and `react-flow-renderer` packages are deleted.
- **Schema-Driven Discovery:** `Ref[P]` fields query `GET /api/resources?provides=<P>`;
  `Slot[C]` / `ProgramSlot[C]` fields query `GET /api/callables?contract=<C>(&kind=program)`.
- **Anti-Slop & Strict Types:** Strict TypeScript (`noUncheckedIndexedAccess`,
  `noUnusedLocals`), zero `any`, zero `@ts-ignore`/`@ts-expect-error`, zero dead
  modules, and every `.ts`/`.tsx` source module `<= 400` lines.
- **Out of Scope (Post-v4):** Native desktop packaging, MCP server/CLI, and live
  mid-run `SteerFrame` steering have zero dead stubs in `ui/`.
