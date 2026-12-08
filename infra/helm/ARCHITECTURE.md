# Deployment ownership (Lumora v4-Final)

`platform` owns the Control Plane (`be`, serving public `/api/*` and internal
`/internal/attempt-gateway/*`) and Temporal `temporal-worker` releases. Both use
the Python 3.14 `lumora-platform` image (`serve` and `worker` commands).
Isolated execution receivers (`lumora-receiver` / `lumora-sandbox`) are Zero-Vault
containers with zero `mongo_uri`, `redis_uri`, or vault master keys — they receive
one per-attempt `AttemptToken` via Run Engine RE-09 and talk exclusively to
`AttemptGateway`.

`identity` authenticates humans; `ui` serves the Developer Cockpit Studio, proxies
`/api` to Control Plane and `/identity/api` to Identity, and blocks `/internal/`
fail-closed. Shared Mongo/Redis/Temporal are external infrastructure.

Charts and release groups are described in [the deployment guide](README.md).
See [the platform architecture](../../docs/architecture/README.md) for contracts,
plugin installation, and feature ownership.
