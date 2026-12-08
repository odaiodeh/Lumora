---
name: ui-knowledge
description: >-
  Domain knowledge for the Lumora v4-Final Developer Cockpit Studio UI under ui/client/src/.
metadata:
  paths: "ui/client/src/**"
---

# Lumora Studio UI (`v4-Final`)

React 18 + TypeScript + Vite + `@xyflow/react` + Zod v4 SPA with Nginx reverse proxy.
Strictly enforces a **6-layer lower-triangular DSM** verified by `ui/tests/architecture.test.ts`.

## 6-Layer Lower-Triangular DSM (`ui/client/src/`)

| Layer | Path | Rules |
| --- | --- | --- |
| 1 | `contracts/` | Pure Zod v4 wire schemas & TypeScript types matching Control Plane REST APIs |
| 2 | `ports/` | Narrow `ControlPlaneClient` port interfaces (Resources, Programs, Admissions, Reviews, Connections, Subscriptions, ExecutionProfiles) |
| 3 | `adapters/` | `HttpControlPlaneClient` + `ResumableExecutionStream` (ONLY layer allowed to call `fetch`) |
| 4 | `domain/` | Pure `graphCodec.ts` (two-way `lumora.graph@1` <-> React Flow), `graphMutations.ts`, `shapeRules.ts`, `occurrenceOverlay.ts` |
| 5 | `features/` | Cohesive product surfaces: `studio/` (Canvas, Inspector, Program Environments, Step Environment, Live Run, JSON Draft), `inbox/`, `library/` (4-tab), `triggers/`, `palette/` (`Cmd+K`) |
| 6 | `shell/` | App shell, navigation rail, context composition |

## Nginx Routing (`ui/deployment/nginx.conf.template`)

- `/internal/*` -> `403` (fail-closed: never expose internal `AttemptGateway` on public UI ingress)
- `/api/executions/*/events` and `/stream` -> Control Plane with `proxy_buffering off` and 600s read timeout
- `/api/*` -> Control Plane (`PLATFORM_IP:PLATFORM_PORT`)
- `/identity/api/*` -> Identity service (`IDENTITY_SVC_IP:IDENTITY_SVC_PORT`)

## Verification

```sh
cd ui
pnpm run typecheck && pnpm run test:arch && pnpm run test:unit && pnpm run test:contracts && pnpm run build && pnpm run test:e2e
```
