---
name: run-platform-tests
description: Run Lumora v4-Final mechanical gates, pure unit suites, live Mongo/Redis/Temporal/K8s/OpenShell integration & E2E suites, and Studio UI tests.
---

# Running Lumora v4-Final Tests

## 1. Mandatory Mechanical Gate (Run After Every Edit)

```sh
./scripts/v4_gate.sh
```

Enforces strict `ruff` (`E,F,I,UP,B,S,ASYNC,C901<=15,ERA001,PIE`), 9x9 lower-triangular DSM,
SDK purity, hexagonal test isolation, zero legacy ratchet (`{}`), doc line budgets, and
anti-slop module/function limits.

## 2. Pure Unit Suites (No Infra Required)

```sh
.venv/bin/pytest \
  platform/tests/sdk \
  platform/tests/catalog \
  platform/tests/resources \
  platform/tests/operations \
  platform/tests/programs \
  platform/tests/connections \
  platform/tests/budgets \
  platform/tests/admissions \
  platform/tests/policy \
  platform/tests/executions \
  platform/tests/domain \
  platform/tests/application \
  platform/tests/adapters
```

## 3. Local Integration Suites (MongoDB, Redis, Temporal)

```sh
.venv/bin/pytest platform/tests \
  --ignore=platform/tests/integration/executions/test_remote_matrix_k8s_openshell.py
```

## 4. Remote Execution Matrix (Kubernetes + OpenShell + Temporal + RE-09 Zero-Vault)

Prepare dedicated isolated infrastructure via [prepare-platform-infra](../prepare-platform-infra/SKILL.md), then run:

```sh
.venv/bin/pytest platform/tests/integration/executions/test_remote_matrix_k8s_openshell.py -v
```

## 5. Developer Cockpit Studio UI Suites

```sh
cd ui
pnpm run typecheck
pnpm run test:arch
pnpm run test:unit
pnpm run test:contracts
pnpm run build
pnpm run test:e2e
```

## 6. Paid Provider Tests (Strictly Opt-In)

Never run paid LLM/coding provider tests unless explicitly instructed with `--live-coding` and bounded budgets.
