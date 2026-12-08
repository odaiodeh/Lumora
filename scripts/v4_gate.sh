#!/usr/bin/env bash
# Fast (<3s) mechanical architecture, lint, DSM, and anti-slop gate for Lumora v4.
# Run after EVERY implementation step AND after EVERY adversarial review-fix pass.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

RUFF="${REPO_ROOT}/.venv/bin/ruff"
PYTEST="${REPO_ROOT}/.venv/bin/pytest"

if [[ ! -x "$RUFF" || ! -x "$PYTEST" ]]; then
  echo "ERROR: Expected project virtualenv at ${REPO_ROOT}/.venv" >&2
  exit 1
fi

V4_CANDIDATES=(
  "platform/src/lumora/sdk"
  "platform/src/lumora/catalog"
  "platform/src/lumora/resources"
  "platform/src/lumora/operations"
  "platform/src/lumora/programs"
  "platform/src/lumora/connections"
  "platform/src/lumora/budgets"
  "platform/src/lumora/admissions"
  "platform/src/lumora/policy"
  "platform/src/lumora/executions/gateway"
  "platform/src/lumora/executions/profiles.py"
  "platform/src/lumora/executions/adapters/run_engine/outbound/profiles.py"
  "platform/src/lumora/api/callables.py"
  "platform/src/lumora/api/execution_profiles.py"
  "platform/src/lumora/api/programs.py"
  "platform/src/lumora/api/connections.py"
  "platform/src/lumora/api/admissions.py"
  "platform/src/lumora/api/admissions_schemas.py"
  "platform/src/lumora/api/subscriptions.py"
  "platform/src/lumora/api/attempt_gateway.py"
  "platform/src/lumora/bootstrap/v4.py"
  "platform/src/lumora/bootstrap/receiver.py"
  "platform/src/lumora/bootstrap/platform.py"
  "platform/src/lumora/bootstrap/http_cli.py"
  "platform/src/lumora/bootstrap/worker.py"
  "platform/src/lumora/bootstrap/worker_context.py"
  "platform/src/lumora/bootstrap/worker_activities.py"
  "platform/src/lumora/bootstrap/worker_support_activities.py"
  "platform/src/lumora/bootstrap/workflow_adapters.py"
  "platform/src/lumora/bootstrap/program_launcher.py"
  "platform/src/lumora/bootstrap/admitted_coordinator.py"
  "platform/src/lumora/bootstrap/admitted_reconcile.py"
  "platform/src/plugins"
  "platform/tests/architecture/test_v4_invariants.py"
  "platform/tests/sdk"
  "platform/tests/catalog"
  "platform/tests/resources"
  "platform/tests/operations"
  "platform/tests/programs"
  "platform/tests/connections"
  "platform/tests/budgets"
  "platform/tests/admissions"
  "platform/tests/policy"
  "platform/tests/executions"
  "platform/tests/integration/operations"
  "platform/tests/integration/programs"
  "platform/tests/integration/connections"
  "platform/tests/integration/budgets"
  "platform/tests/integration/admissions"
  "platform/tests/integration/policy"
  "platform/tests/integration/executions"
  "platform/tests/support/testing_plugin.py"
  "platform/tests/support/m4_temporal_fixtures.py"
  "platform/tests/support/m6_fixtures.py"
  "platform/tests/support/m6_re09_worker.py"
)

EXISTING_TARGETS=()
for target in "${V4_CANDIDATES[@]}"; do
  if [[ -e "$target" ]]; then
    EXISTING_TARGETS+=("$target")
  fi
done

echo "[v4_gate] Running strict ruff check (E,F,I,UP,B,S,ASYNC,C901<=15,ERA001,PIE)..."
"$RUFF" check "${EXISTING_TARGETS[@]}"

echo "[v4_gate] Running architecture, DSM, hexagonal & anti-slop AST invariants..."
"$PYTEST" -q platform/tests/architecture/

echo "[v4_gate] PASSED."
