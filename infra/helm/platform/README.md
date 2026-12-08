# Lumora v4 Control Plane, Temporal Worker & Zero-Vault Receiver Deployment

The Control Plane (`be`) and Temporal worker (`temporal-worker`) share the Python 3.14
`lumora-platform` image (`ENTRYPOINT ["lumora-platform"]`). `be` runs
`serve --host 0.0.0.0 --port <service.port>` (exposing `/api/*`, `/api/health`, and
internal `/internal/attempt-gateway/*`); `temporal-worker` runs `worker`.

Isolated execution receivers (Kubernetes Jobs / OpenShell sandboxes) run the Zero-Vault
`lumora-receiver` / `lumora-sandbox` image built with `lumora[receiver,telemetry]` —
installing **zero** `pymongo` or `redis` drivers and receiving **zero** `mongo_uri`,
`redis_uri`, or vault master keys (ADR-0002 S-05). Each attempt receives a single
short-lived `AttemptToken` out of band via Run Engine RE-09 (`attempt_envelope`) and
calls `LUMORA_ATTEMPT_GATEWAY_URL` exclusively.

## Configuration

- Set identical `LUMORA_HOST` (`runner_type: "temporal"`, endpoint, namespace, task
  queue `lumora-programs-v4`) and `LUMORA_ATTEMPT_GATEWAY_URL` on Control Plane and
  worker.
- Supply `LUMORA_MONGO_URI`, `LUMORA_REDIS_URL`, `LUMORA_CREDENTIAL_ENCRYPTION_KEY`,
  `LUMORA_ATTEMPT_TOKEN_SIGNING_KEY`, and `LUMORA_SECRET_KEY` strictly through Kubernetes
  Secrets mounted only on Control Plane and Temporal worker — never on receiver pods.
- Configure `LUMORA_EXECUTION_PROFILES` and `LUMORA_PROFILE_ACCESS` to expose approved
  named-environment profiles (`GET /api/execution-profiles`).
- `be` probes `GET /api/health` on its configured service port.

```sh
helm lint ./be
helm lint ./temporal-worker
helm lint ./lumora-platform-shared-storage
helm template lumora-api ./be -f ../values/platform-resource-values.yaml
helm template lumora-worker ./temporal-worker -f ../values/platform-resource-values.yaml
```
